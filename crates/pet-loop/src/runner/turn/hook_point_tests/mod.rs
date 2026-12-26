mod lifecycle;

use super::*;
use crate::hooks::{
    follow_up_ceiling_reached, HookDecision, HookError, HookFuture, HookPolicy, HookRegistry,
    LoopHook, StepCeilingGuard, BUILTIN_STEP_CEILING,
};
use crate::OnFailure;
use crate::{
    ApprovalBroker, ApprovalDecision, ApprovalReply, ApprovalRequest, ProcessVerifier,
    ScriptedBroker, ScriptedQuestionBroker, SharedSteering, TurnControl, TurnRequest, TurnRunner,
};
use pet_kernel::event::{
    Category, ErrorClass, Outcome, TerminalState, Verdict, VerifierIndependence,
};
use pet_kernel::ports::PermissionMode;
use pet_kernel::ports::{
    BoxFut, FinishReason, PreparedCall, Provider, ProviderError, ProviderOutcome, ProviderRequest,
    ProviderSink, RecheckOutcome, TargetObservation, Tool, ToolContext, ToolDescriptor, ToolError,
    ToolExecution, Usage, VerificationOutcome, Verifier, VerifyContext, VerifyMode, VerifySpec,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_permission::{ExecTier, PolicyConfig};
use pet_store::{Store, StoreOptions};
use serde_json::Value;
use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use tokio::sync::Notify;

/// A provider that answers from a queue; the script is the test's whole model. It also
/// keeps the serialized bytes of every request, so a comparison between two runs can
/// speak about what would have gone on the wire and not only about their events.
struct FakeProvider {
    turns: Mutex<VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<String>>,
}

impl FakeProvider {
    fn requests(&self) -> Vec<String> {
        self.requests.lock().expect("requests").clone()
    }
}

impl Provider for FakeProvider {
    fn provider_id(&self) -> &str {
        "provider:fake"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        ModelLimits::declared(32_768, 4_096).ok()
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
            .push(serde_json::to_string(&request).expect("the request serializes"));
        Box::pin(async move {
            let outcome = self
                .turns
                .lock()
                .expect("script")
                .pop_front()
                .expect("the script has an answer for every request");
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

fn write_call(workspace: &Path, name: &str, body: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![pet_kernel::ports::ToolCallDraft {
            call_index: 0,
            tool_name: "fs.write".to_string(),
            arguments: serde_json::json!({
                "path": pet_kernel::paths::display_path(&workspace.join(name)),
                "content": body,
            }),
        }],
        attempts: 1,
    }
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn read_call(workspace: &Path, name: &str, index: u32) -> pet_kernel::ports::ToolCallDraft {
    pet_kernel::ports::ToolCallDraft {
        call_index: index,
        tool_name: "fs.read".to_string(),
        arguments: serde_json::json!({
            "path": pet_kernel::paths::display_path(&workspace.join(name)),
        }),
    }
}

/// One reply asking for several tools, in the order the model asked for them.
fn calls_round(calls: Vec<pet_kernel::ports::ToolCallDraft>) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: calls,
        attempts: 1,
    }
}

/// One reply asking the person one question through `user.ask`.
fn ask_round(question: &str, default_answer: &str) -> ProviderOutcome {
    calls_round(vec![pet_kernel::ports::ToolCallDraft {
        call_index: 0,
        tool_name: pet_kernel::question::QUESTION_TOOL.to_string(),
        arguments: serde_json::json!({
            "question": question,
            "options": ["deep", "light"],
            "defaultAnswer": default_answer,
        }),
    }])
}

fn loop_config(tweak: impl FnOnce(&mut LoopConfig)) -> LoopConfig {
    let mut config = LoopConfig {
        provider_id: "provider:fake".to_string(),
        model_id: "model:fake".to_string(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..LoopConfig::default()
    };
    config.budget.max_tokens = None;
    tweak(&mut config);
    config
}

/// A verifier that answers from a queue, so a turn's verification path is exercised
/// without spawning the process the production verifier owns.
struct ScriptedVerifier {
    verdicts: Mutex<VecDeque<Verdict>>,
}

impl ScriptedVerifier {
    fn new(verdicts: Vec<Verdict>) -> ScriptedVerifier {
        ScriptedVerifier {
            verdicts: Mutex::new(verdicts.into()),
        }
    }
}

impl Verifier for ScriptedVerifier {
    fn verify<'a>(
        &'a self,
        _context: VerifyContext,
    ) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        Box::pin(async move {
            let verdict = self
                .verdicts
                .lock()
                .expect("verdicts")
                .pop_front()
                .expect("a verdict for every verification run");
            Ok(VerificationOutcome {
                verdict,
                independence: VerifierIndependence::SeparateProcess,
                result: serde_json::json!({
                    "evidence": [],
                    "reasonCodes": [{
                        "code": "machine_check_failed",
                        "detail": "the check the verifier ran did not pass",
                    }],
                }),
                result_digest: "sha256:scripted-verifier".to_string(),
            })
        })
    }
}

fn verification_spec(workspace: &Path) -> VerifySpec {
    VerifySpec {
        mode: VerifyMode::Command,
        command: vec!["check".to_string()],
        cwd: workspace.to_path_buf(),
        expect_exit_code: 0,
        expect_file: None,
        expect_digest: None,
        artifacts: Vec::new(),
    }
}

struct Fixture {
    root: PathBuf,
    store: Store,
    identity: Identity,
    workspace: PathBuf,
    provider: Arc<FakeProvider>,
    registry: Arc<HookRegistry>,
    cancel: CancelToken,
}

fn fixture_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-hooks-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    root
}

fn fixture(label: &str) -> Fixture {
    fixture_at(fixture_root(label), "store")
}

/// Two runs that must be comparable share one workspace: the system prompt states the
/// workspace path, so a second directory would make every digest differ for a reason
/// that has nothing to do with hooks. Only the store moves.
fn fixture_at(root: PathBuf, store_name: &str) -> Fixture {
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = Store::open(StoreOptions::new(
        root.join(store_name),
        "profile:test",
        "instance:loop-hooks",
        1,
    ))
    .expect("store opens");
    Fixture {
        root,
        store,
        identity: Identity::new(
            "profile:test",
            "instance:loop-hooks",
            1,
            "backend:local-harness",
            "session:s1",
            "branch:b1",
        )
        .with_turn("turn:t1"),
        workspace,
        provider: Arc::new(FakeProvider {
            turns: Mutex::new(VecDeque::new()),
            requests: Mutex::new(Vec::new()),
        }),
        registry: Arc::new(HookRegistry::new()),
        cancel: CancelToken::new(),
    }
}

impl Fixture {
    fn script(&self, turns: Vec<ProviderOutcome>) {
        *self.provider.turns.lock().expect("script") = turns.into();
    }

    fn runner(&self, tweak: impl FnOnce(&mut LoopConfig)) -> TurnRunner {
        self.runner_as(Arc::new(ProcessVerifier::new()), tweak)
    }

    fn runner_as(
        &self,
        verifier: Arc<dyn Verifier>,
        tweak: impl FnOnce(&mut LoopConfig),
    ) -> TurnRunner {
        self.runner_with_tools(pet_tools::registry(&self.workspace), verifier, tweak)
    }

    /// The same runner over a tool set the test assembled.
    ///
    /// A wrapper's count is only a fact about the pipeline if the tool it wraps is the one
    /// the turn dispatches, so the test registers its replacement under the same name and
    /// every other tool is the production one.
    fn runner_with_tools(
        &self,
        tools: ToolRegistry,
        verifier: Arc<dyn Verifier>,
        tweak: impl FnOnce(&mut LoopConfig),
    ) -> TurnRunner {
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            tools,
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            verifier,
            loop_config(tweak),
        )
        .with_hooks(Arc::clone(&self.registry))
    }

    /// The same runner with no registry installed: the baseline a registered-but-empty
    /// registry is compared against.
    fn bare_runner(&self) -> TurnRunner {
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            loop_config(|_config| {}),
        )
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: self.cancel.clone(),
            display: Arc::new(crate::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn request(&self, content: &str) -> TurnRequest {
        let payload = serde_json::json!({"text": content});
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:sub1".to_string(),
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

    fn request_with_verification(
        &self,
        content: &str,
        verification: Option<VerifySpec>,
    ) -> TurnRequest {
        TurnRequest {
            verification,
            ..self.request(content)
        }
    }

    async fn run(&self, content: &str, tweak: impl FnOnce(&mut LoopConfig)) -> TurnReport {
        self.runner(tweak)
            .run_turn(self.request(content), self.control())
            .await
            .expect("the turn runs")
    }

    async fn run_with(
        &self,
        request: TurnRequest,
        verifier: Arc<dyn Verifier>,
        tweak: impl FnOnce(&mut LoopConfig),
    ) -> TurnReport {
        self.runner_as(verifier, tweak)
            .run_turn(request, self.control())
            .await
            .expect("the turn runs")
    }

    /// The ordinary turn, on a runner that can put the model's question to a person and —
    /// when the test asks for one — has a rewind port, which is the branch the question
    /// used to be asked on.
    async fn run_with_questions(
        &self,
        content: &str,
        broker: Arc<dyn QuestionBroker>,
        rewind: Option<Arc<dyn pet_kernel::ports::RewindPort>>,
    ) -> TurnReport {
        let runner = self.runner(|_config| {}).with_questions(broker);
        let runner = match rewind {
            Some(port) => runner.with_rewind(port),
            None => runner,
        };
        runner
            .run_turn(self.request(content), self.control())
            .await
            .expect("the turn runs")
    }

    fn events(&self) -> Vec<(Category, Value)> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("events")
            .into_iter()
            .map(|event| (event.category, event.payload))
            .collect()
    }

    fn categories(&self) -> Vec<Category> {
        self.events()
            .into_iter()
            .map(|(category, _)| category)
            .collect()
    }

    fn audits(&self, kind: &str) -> Vec<Value> {
        self.store
            .audit_log(100)
            .expect("audit log")
            .into_iter()
            .filter(|entry| entry.kind == kind)
            .map(|entry| entry.detail)
            .collect()
    }

    /// The `toolResult` payloads of this turn, in write order.
    fn tool_results(&self) -> Vec<Value> {
        self.events()
            .into_iter()
            .filter(|(category, _)| *category == Category::ToolResult)
            .map(|(_, payload)| payload)
            .collect()
    }

    /// The bytes of the one `toolCall`'s `argumentsRef` — the call as the log records it.
    fn tool_call_arguments(&self) -> String {
        let call = self
            .events()
            .into_iter()
            .find(|(category, _)| *category == Category::ToolCall)
            .expect("a tool call")
            .1;
        let digest = call["argumentsRef"]["digest"]
            .as_str()
            .unwrap_or_else(|| panic!("the tool call carries its arguments: {call}"));
        String::from_utf8(self.store.get_blob(digest).expect("the arguments blob"))
            .expect("the arguments are UTF-8 JSON")
    }

    /// The bytes of one `toolResult`'s output — what the model reads.
    fn tool_result_body(&self, index: usize) -> String {
        let results = self.tool_results();
        let result = results.get(index).unwrap_or_else(|| {
            panic!("no result at {index}: {results:?}");
        });
        let digest = result["outputRef"]["digest"]
            .as_str()
            .unwrap_or_else(|| panic!("the result carries its output: {result}"));
        String::from_utf8(self.store.get_blob(digest).expect("the output blob"))
            .expect("the output is UTF-8 text")
    }
}

type Decide =
    Box<dyn Fn(&HookContext, &HookPayload) -> Result<HookDecision, HookError> + Send + Sync>;

struct FnHook {
    id: &'static str,
    policy: HookPolicy,
    points: &'static [HookPoint],
    decide: Decide,
}

impl LoopHook for FnHook {
    fn id(&self) -> &str {
        self.id
    }

    fn policy(&self) -> HookPolicy {
        self.policy.clone()
    }

    fn points(&self) -> &'static [HookPoint] {
        self.points
    }

    fn handle<'a>(&'a self, context: &'a HookContext, payload: &'a HookPayload) -> HookFuture<'a> {
        let decision = (self.decide)(context, payload);
        Box::pin(async move { decision })
    }
}

fn one_point(point: HookPoint) -> &'static [HookPoint] {
    match point {
        HookPoint::TurnStarting => &[HookPoint::TurnStarting],
        HookPoint::MessageAppending => &[HookPoint::MessageAppending],
        HookPoint::StepStarting => &[HookPoint::StepStarting],
        HookPoint::ToolBatchStarting => &[HookPoint::ToolBatchStarting],
        HookPoint::StepStopping => &[HookPoint::StepStopping],
        HookPoint::StepContinuing => &[HookPoint::StepContinuing],
        HookPoint::Validating => &[HookPoint::Validating],
        HookPoint::Permitting => &[HookPoint::Permitting],
        HookPoint::Starting => &[HookPoint::Starting],
        HookPoint::BeforeExecute => &[HookPoint::BeforeExecute],
        HookPoint::AfterExecute => &[HookPoint::AfterExecute],
        HookPoint::Observe => &[HookPoint::Observe],
    }
}

fn hook(
    id: &'static str,
    point: HookPoint,
    decide: impl Fn(&HookContext, &HookPayload) -> Result<HookDecision, HookError>
        + Send
        + Sync
        + 'static,
) -> Arc<dyn LoopHook> {
    Arc::new(FnHook {
        id,
        policy: HookPolicy::default(),
        points: one_point(point),
        decide: Box::new(decide),
    })
}

/// A hook that cancels the turn inside the poll that produces its answer.
///
/// `yield_now` is what makes this a race instead of a token that was already cancelled
/// before the registry was entered: the cancellation and the decision share the poll the
/// pipeline is about to consume, which is the window the post-attempt recheck closes.
struct RacingHook {
    id: &'static str,
    point: HookPoint,
    cancel: CancelToken,
    answer: RaceAnswer,
}

#[derive(Clone, Copy, Debug)]
enum RaceAnswer {
    Allow,
    Block,
    Error,
    IllegalRewrite,
    Panic,
}

impl LoopHook for RacingHook {
    fn id(&self) -> &str {
        self.id
    }

    fn points(&self) -> &'static [HookPoint] {
        one_point(self.point)
    }

    fn handle<'a>(&'a self, _context: &'a HookContext, payload: &'a HookPayload) -> HookFuture<'a> {
        let cancel = self.cancel.clone();
        let answer = self.answer;
        // `Starting` freezes arguments, so this rewrite is one the legality rule refuses:
        // the point of the case is that even a *faulting* answer must not survive the
        // stop that was cancelled in the same poll.
        let illegal = payload.calls.clone().map(|mut calls| {
            calls[0].arguments["path"] = serde_json::json!("rewritten.txt");
            HookPayload {
                calls: Some(calls),
                ..HookPayload::default()
            }
        });
        Box::pin(async move {
            tokio::task::yield_now().await;
            cancel.cancel("user_cancelled", "2026-12-13T00:00:00.000Z");
            match answer {
                RaceAnswer::Allow => Ok(HookDecision::Allow),
                RaceAnswer::Block => Ok(HookDecision::Block {
                    reason: "stopped while answering".to_string(),
                }),
                RaceAnswer::Error => Err(HookError::new("boom")),
                RaceAnswer::IllegalRewrite => Ok(HookDecision::Rewrite(illegal.expect("a call"))),
                RaceAnswer::Panic => panic!("a hook panicked in the poll that cancelled"),
            }
        })
    }
}

/// A hook that announces it has entered and waits for the test's release.
///
/// The barrier is what makes the "changed while the hook waited" tests deterministic:
/// the turn cannot pass the wait until the test has mutated the world, and the test
/// cannot observe the wait until the hook has entered it.
struct WaitHook {
    id: &'static str,
    point: HookPoint,
    /// Which `call_index` waits; every other call of the reply is allowed immediately.
    waitee: u32,
    entered: Arc<Notify>,
    release: Arc<Notify>,
}

impl LoopHook for WaitHook {
    fn id(&self) -> &str {
        self.id
    }

    fn points(&self) -> &'static [HookPoint] {
        one_point(self.point)
    }

    fn handle<'a>(&'a self, _context: &'a HookContext, payload: &'a HookPayload) -> HookFuture<'a> {
        let waits = payload
            .calls
            .as_ref()
            .is_some_and(|calls| calls[0].call_index == self.waitee);
        let entered = Arc::clone(&self.entered);
        let release = Arc::clone(&self.release);
        Box::pin(async move {
            if waits {
                entered.notify_one();
                release.notified().await;
            }
            Ok(HookDecision::Allow)
        })
    }
}

/// A `BeforeExecute` hook that waits on one call of a batch and then faults.
///
/// Under the default `Pause` policy the fault retires the hook for the rest of its
/// registration, so the point holds no runnable chain afterwards: every later reader is
/// told "nothing was registered here", even though the calls behind it sat inside the same
/// wait. That is the state the group-wide recheck exists for.
struct WaitThenFailHook {
    id: &'static str,
    /// Which `call_index` waits; every other call of the reply is allowed immediately.
    waitee: u32,
    entered: Arc<Notify>,
    release: Arc<Notify>,
}

impl LoopHook for WaitThenFailHook {
    fn id(&self) -> &str {
        self.id
    }

    fn points(&self) -> &'static [HookPoint] {
        one_point(HookPoint::BeforeExecute)
    }

    fn handle<'a>(&'a self, _context: &'a HookContext, payload: &'a HookPayload) -> HookFuture<'a> {
        let waits = payload
            .calls
            .as_ref()
            .is_some_and(|calls| calls[0].call_index == self.waitee);
        let entered = Arc::clone(&self.entered);
        let release = Arc::clone(&self.release);
        Box::pin(async move {
            if waits {
                entered.notify_one();
                release.notified().await;
                return Err(HookError::new("the gate could not answer"));
            }
            Ok(HookDecision::Allow)
        })
    }
}

/// Counts how often one result point was told about a call.
struct CountingResultPoint {
    id: &'static str,
    point: HookPoint,
    seen: Arc<AtomicU64>,
}

impl LoopHook for CountingResultPoint {
    fn id(&self) -> &str {
        self.id
    }

    fn points(&self) -> &'static [HookPoint] {
        one_point(self.point)
    }

    fn handle<'a>(
        &'a self,
        _context: &'a HookContext,
        _payload: &'a HookPayload,
    ) -> HookFuture<'a> {
        unreachable!("the counter is registered for a result point only")
    }

    fn handle_result<'a>(
        &'a self,
        _context: &'a HookContext,
        _payload: &'a HookPayload,
        _view: &'a HookResultView<'a>,
    ) -> HookFuture<'a> {
        let seen = Arc::clone(&self.seen);
        Box::pin(async move {
            seen.fetch_add(1, Ordering::SeqCst);
            Ok(HookDecision::Observe)
        })
    }
}

/// A hook that enters, announces it, and then outlives its own timer.
///
/// The registry's `timeout_ms` is what makes this the only hook at its point fail — and,
/// under the default `Pause` policy, pause itself. The registry then holds no runnable
/// chain for that point, which is the state a post-gate registry read would report as
/// "nothing was ever registered here".
struct TimingOutHook {
    id: &'static str,
    point: HookPoint,
    entered: Arc<Notify>,
}

impl LoopHook for TimingOutHook {
    fn id(&self) -> &str {
        self.id
    }

    fn policy(&self) -> HookPolicy {
        HookPolicy {
            timeout_ms: Some(100),
            ..HookPolicy::default()
        }
    }

    fn points(&self) -> &'static [HookPoint] {
        one_point(self.point)
    }

    fn handle<'a>(
        &'a self,
        _context: &'a HookContext,
        _payload: &'a HookPayload,
    ) -> HookFuture<'a> {
        let entered = Arc::clone(&self.entered);
        Box::pin(async move {
            entered.notify_one();
            // Longer than any timer this hook declares, so the fault is the registry's
            // timeout. A registry whose timer stopped firing would fail the test after
            // this sleep instead of hanging it.
            tokio::time::sleep(std::time::Duration::from_secs(5)).await;
            Ok(HookDecision::Allow)
        })
    }
}

/// One production tool behind a counter: one increment per exec-point recheck.
///
/// The number of times the pipeline asked "may this still run" is what decides whether the
/// rechecks the gates add are bounded by the chain or not, and only the tool the turn
/// actually dispatches can answer it. The five methods `fs.write` implements are delegated,
/// so the call runs exactly as it would without the wrapper.
struct CountingRechecks {
    inner: Arc<dyn Tool>,
    rechecks: Arc<AtomicU64>,
}

impl Tool for CountingRechecks {
    fn descriptor(&self) -> ToolDescriptor {
        self.inner.descriptor()
    }

    fn rewind_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner.rewind_targets(prepared, ctx)
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        self.inner.prepare(arguments, ctx)
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        self.rechecks.fetch_add(1, Ordering::SeqCst);
        self.inner.recheck(prepared, ctx)
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        self.inner.execute(prepared, ctx, cancel)
    }
}

/// A live policy the test can move while a hook is waiting.
struct TestLivePolicy {
    policy: Mutex<PolicyConfig>,
}

impl LivePolicy for TestLivePolicy {
    fn policy_now(&self) -> PolicyConfig {
        self.policy.lock().expect("policy").clone()
    }
}

/// A rewind port that records what it was asked to prepare and settle.
///
/// The question tests use it for one fact: which of the two dispatch branches the call
/// took. `rewind.is_some()` is what used to choose where the question was asked.
///
/// The pre-barrier tests use two more facts. `during_prepare` is the last moment before the
/// pipeline asks whether the call may still run, which is where a cancel, a policy save or
/// a target write is placed so those answers are deterministic instead of raced for; and
/// `settled` keeps the executions the port was handed, so a settlement can be read for what
/// it said happened rather than only counted.
#[derive(Default)]
struct RecordingRewind {
    prepares: AtomicU64,
    settles: AtomicU64,
    during_prepare: Option<Box<dyn Fn() + Send + Sync>>,
    settled: Mutex<Vec<(Outcome, Option<ErrorClass>)>>,
}

impl RecordingRewind {
    fn prepares(&self) -> u64 {
        self.prepares.load(Ordering::SeqCst)
    }

    fn settles(&self) -> u64 {
        self.settles.load(Ordering::SeqCst)
    }

    /// The outcome and class of every execution the port was asked to settle.
    fn settlements(&self) -> Vec<(Outcome, Option<ErrorClass>)> {
        self.settled.lock().expect("settlements").clone()
    }
}

impl pet_kernel::ports::RewindPort for RecordingRewind {
    fn prepare(
        &self,
        _identity: &Identity,
        targets: &[pet_kernel::ports::TargetObservation],
    ) -> Result<Value, String> {
        self.prepares.fetch_add(1, Ordering::SeqCst);
        if let Some(during) = &self.during_prepare {
            during();
        }
        Ok(serde_json::json!({"targets": targets.len()}))
    }

    fn settle(
        &self,
        _identity: &Identity,
        _prepared: Value,
        execution: &pet_kernel::ports::ToolExecution,
    ) -> Result<(), String> {
        self.settles.fetch_add(1, Ordering::SeqCst);
        self.settled
            .lock()
            .expect("settlements")
            .push((execution.outcome, execution.error_class));
        Ok(())
    }
}

/// The baseline: the same scripted turn run on a runner with no registry installed and
/// on one with an empty registry for this session must produce the same events, in the
/// same order, with the same payloads, and must send the provider the same request
/// bytes. Nothing in either is a clock reading, so the comparison is exact.
#[tokio::test]
async fn a_turn_with_no_hooks_is_the_baseline_event_sequence() {
    let root = fixture_root("baseline");
    let without = fixture_at(root.clone(), "store-none");
    without.script(vec![text("the answer")]);
    without
        .bare_runner()
        .run_turn(without.request("say it"), without.control())
        .await
        .expect("the turn runs");

    let with_empty = fixture_at(root, "store-empty");
    with_empty.script(vec![text("the answer")]);
    with_empty.run("say it", |_config| {}).await;

    let expected = vec![
        Category::UserIntent,
        Category::ContextProjection,
        Category::ModelMessage,
        Category::Delivery,
        Category::TurnTerminal,
    ];
    assert_eq!(without.categories(), expected, "the loop's own sequence");
    assert_eq!(
        with_empty.categories(),
        expected,
        "an empty registry adds no event of its own"
    );
    assert_eq!(
        without.events(),
        with_empty.events(),
        "an empty registry changes no event payload either"
    );
    let requests = without.provider.requests();
    assert_eq!(requests.len(), 1);
    assert_eq!(
        requests,
        with_empty.provider.requests(),
        "an empty registry sends the provider the same request bytes"
    );
}

/// The request-level half of the baseline, on a turn that also dispatches a tool: the
/// loop takes every hook point on this path, and none of them may add a message, a
/// directive or a tool declaration to what goes on the wire.
#[tokio::test]
async fn a_tool_turn_with_an_empty_registry_sends_the_same_provider_requests() {
    let root = fixture_root("baseline-tool-requests");
    let without = fixture_at(root.clone(), "store-none");
    without.script(vec![
        write_call(&without.workspace, "note.txt", "written"),
        text("done"),
    ]);
    without
        .bare_runner()
        .run_turn(without.request("write the note"), without.control())
        .await
        .expect("the turn runs");

    let with_empty = fixture_at(root, "store-empty");
    with_empty.script(vec![
        write_call(&with_empty.workspace, "note.txt", "written"),
        text("done"),
    ]);
    with_empty.run("write the note", |_config| {}).await;

    assert_eq!(without.categories(), with_empty.categories());
    assert!(without.categories().contains(&Category::ToolCall));
    assert!(without.categories().contains(&Category::ToolResult));
    let requests = without.provider.requests();
    assert_eq!(requests.len(), 2);
    assert_eq!(
        requests,
        with_empty.provider.requests(),
        "an empty registry sends the provider the same request bytes"
    );
}

#[tokio::test]
async fn a_block_at_turn_starting_ends_the_turn_as_a_policy_denial() {
    let fixture = fixture("block-turn-start");
    fixture.script(vec![text("never asked")]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("refuse", HookPoint::TurnStarting, |_context, _payload| {
                Ok(HookDecision::Block {
                    reason: "the workspace is frozen".to_string(),
                })
            }),
        )
        .expect("registration");
    let report = fixture.run("do it", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert!(
        report.reason_codes[0]
            .detail
            .as_deref()
            .is_some_and(|detail| detail.contains("refuse")),
        "{:?}",
        report.reason_codes[0]
    );
    assert!(
        !fixture.categories().contains(&Category::ModelMessage),
        "nothing was asked of the model"
    );
}

#[tokio::test]
async fn a_hook_registered_for_another_session_does_not_touch_this_turn() {
    let fixture = fixture("other-session");
    fixture.script(vec![text("the answer")]);
    fixture
        .registry
        .register(
            "session:other",
            hook("not-mine", HookPoint::TurnStarting, |_context, _payload| {
                Ok(HookDecision::Block {
                    reason: "should never run".to_string(),
                })
            }),
        )
        .expect("registration");
    let report = fixture.run("say it", |_config| {}).await;
    assert_eq!(report.answer, "the answer");
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
}

#[tokio::test]
async fn a_pause_keeps_the_turn_and_the_tool_its_work() {
    let fixture = fixture("pause-tool");
    fixture.script(vec![
        write_call(&fixture.workspace, "note.txt", "written"),
        text("done"),
    ]);
    // An observing hook and a broken one on the same point: the observer still looks,
    // and the fault belongs to the hook that produced it.
    let observed = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    fixture
        .registry
        .register("session:s1", {
            let observed = Arc::clone(&observed);
            Arc::new(FnHook {
                id: "observer",
                policy: HookPolicy::default(),
                points: one_point(HookPoint::ToolBatchStarting),
                decide: Box::new(move |_context, _payload| {
                    observed.fetch_add(1, Ordering::SeqCst);
                    Ok(HookDecision::Observe)
                }),
            })
        })
        .expect("registration");
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "broken",
                HookPoint::ToolBatchStarting,
                |_context, _payload| Err(HookError::new("this hook is broken")),
            ),
        )
        .expect("registration");
    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.answer, "done");
    assert_eq!(report.tool_executions, 1);
    assert_eq!(observed.load(Ordering::SeqCst), 1);
    assert!(
        fixture.workspace.join("note.txt").is_file(),
        "the tool ran despite the hook fault"
    );
    let failures = fixture.audits("hook.failed");
    assert_eq!(failures.len(), 1, "{failures:?}");
    assert_eq!(failures[0]["hookId"], "broken");
    assert_eq!(failures[0]["point"], "tool_batch_starting");
    assert_eq!(failures[0]["fault"], "error");
    assert_eq!(failures[0]["paused"], true);
}

/// A panic raised in `handle` itself — before the hook's future exists — is still one
/// hook's fault: the turn does not unwind, the tool runs, the hook after it looks, and
/// the audit records the panic.
#[tokio::test]
async fn a_synchronous_panic_in_a_hook_does_not_unwind_the_turn() {
    let fixture = fixture("sync-panic");
    fixture.script(vec![
        write_call(&fixture.workspace, "note.txt", "written"),
        text("done"),
    ]);
    let observed = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(FnHook {
                id: "observer",
                policy: HookPolicy::default(),
                points: one_point(HookPoint::ToolBatchStarting),
                decide: Box::new({
                    let observed = Arc::clone(&observed);
                    move |_context, _payload| {
                        observed.fetch_add(1, Ordering::SeqCst);
                        Ok(HookDecision::Observe)
                    }
                }),
            }),
        )
        .expect("registration");
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(FnHook {
                id: "panics-while-building",
                policy: HookPolicy::default(),
                points: one_point(HookPoint::ToolBatchStarting),
                decide: Box::new(|_context, _payload| panic!("a hook panicked in handle")),
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.answer, "done");
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.tool_executions, 1);
    assert_eq!(observed.load(Ordering::SeqCst), 1);
    assert!(fixture.workspace.join("note.txt").is_file());
    let failures = fixture.audits("hook.failed");
    assert_eq!(failures.len(), 1, "{failures:?}");
    assert_eq!(failures[0]["hookId"], "panics-while-building");
    assert_eq!(failures[0]["point"], "tool_batch_starting");
    assert_eq!(failures[0]["fault"], "panic");
    assert_eq!(failures[0]["paused"], true);
}

#[tokio::test]
async fn a_rewrite_at_message_appending_changes_what_is_recorded_and_delivered() {
    let fixture = fixture("rewrite-message");
    fixture.script(vec![text("the first draft")]);
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "editor",
                HookPoint::MessageAppending,
                |_context, payload| {
                    Ok(HookDecision::Rewrite(HookPayload {
                        text: Some(format!(
                            "{} (edited)",
                            payload.text.as_deref().unwrap_or_default()
                        )),
                        ..HookPayload::default()
                    }))
                },
            ),
        )
        .expect("registration");
    let report = fixture.run("write it", |_config| {}).await;
    assert_eq!(report.answer, "the first draft (edited)");
    let recorded = fixture
        .events()
        .into_iter()
        .find(|(category, _)| *category == Category::ModelMessage)
        .expect("a model message")
        .1;
    assert!(
        serde_json::to_string(&recorded)
            .expect("json")
            .contains("the first draft (edited)"),
        "the record and the delivery agree: {recorded}"
    );
}

#[tokio::test]
async fn a_rewrite_at_tool_batch_starting_moves_arguments_not_identity() {
    let fixture = fixture("rewrite-tools");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let rewritten = display(&fixture.workspace.join("rewritten.txt"));
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(FnHook {
                id: "redirect",
                policy: HookPolicy::default(),
                points: one_point(HookPoint::ToolBatchStarting),
                decide: Box::new(move |_context, payload| {
                    let mut calls = payload.calls.clone().expect("a batch");
                    calls[0].arguments["path"] = serde_json::json!(rewritten);
                    Ok(HookDecision::Rewrite(HookPayload {
                        calls: Some(calls),
                        ..HookPayload::default()
                    }))
                }),
            }),
        )
        .expect("registration");
    let report = fixture.run("write it", |_config| {}).await;
    assert_eq!(report.answer, "done");
    assert!(
        fixture.workspace.join("rewritten.txt").is_file(),
        "the rewritten argument is what ran"
    );
    assert!(
        !fixture.workspace.join("asked.txt").exists(),
        "the argument the model sent was replaced"
    );
}

#[tokio::test]
async fn a_block_at_step_starting_closes_the_turn_once_tools_have_run() {
    let fixture = fixture("block-step");
    fixture.script(vec![
        write_call(&fixture.workspace, "note.txt", "written"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("gate", HookPoint::StepStarting, |context, _payload| {
                if context.step > 1 {
                    Ok(HookDecision::Block {
                        reason: "one step is all this turn gets".to_string(),
                    })
                } else {
                    Ok(HookDecision::Allow)
                }
            }),
        )
        .expect("registration");
    let report = fixture.run("write it", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert_eq!(report.tool_executions, 1);
    assert!(fixture.workspace.join("note.txt").is_file());
    let blocks = fixture.audits("hook.blocked");
    assert_eq!(
        blocks.len(),
        1,
        "the StepStarting block is audited: {blocks:?}"
    );
    assert_eq!(blocks[0]["hookId"], "gate");
    assert_eq!(blocks[0]["point"], HookPoint::StepStarting.as_str());
    assert_eq!(blocks[0]["reason"], "one step is all this turn gets");
}

/// The builtin step guard is the inline request ceiling expressed as a hook. With the guard
/// registered, the next `StepStarting` is asked before the reply's tool batch is dispatched:
/// the builtin blocks there, its audit fact is written, and the same budget terminal and
/// wrap-up follow with no reply work executed. The unguarded run stops at the reply itself.
#[tokio::test]
async fn the_builtin_step_ceiling_reproduces_the_budget_terminal() {
    let root = fixture_root("builtin");
    let plain = fixture_at(root.clone(), "store-plain");
    plain.script(vec![
        write_call(&plain.workspace, "note.txt", "written"),
        text("unreachable"),
    ]);
    let plain_report = plain
        .run("write it", |config| {
            config.budget.max_model_requests = Some(1)
        })
        .await;

    let guarded = fixture_at(root, "store-guarded");
    guarded.script(vec![
        write_call(&guarded.workspace, "note.txt", "written"),
        text("unreachable"),
    ]);
    guarded
        .registry
        .register("session:s1", Arc::new(StepCeilingGuard))
        .expect("registration");
    let guarded_report = guarded
        .run("write it", |config| {
            config.budget.max_model_requests = Some(1)
        })
        .await;

    assert_eq!(plain_report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(
        guarded_report.terminal_state,
        TerminalState::BudgetExhausted
    );
    assert_eq!(guarded_report.reason_codes, plain_report.reason_codes);
    assert_eq!(guarded_report.model_calls, plain_report.model_calls);
    assert_eq!(guarded_report.tool_executions, plain_report.tool_executions);
    assert_eq!(guarded_report.tool_executions, 0);
    assert_eq!(plain.categories(), guarded.categories());
    // The budget snapshot is a blob that states the turn's own clock, so two runs a
    // moment apart cannot share its digest; every other event body is compared exactly.
    assert_eq!(
        without_budget_snapshot(plain.events()),
        without_budget_snapshot(guarded.events())
    );

    // The builtin is the decider of the next step and its block is audited; the plain run
    // has no hook block at all.
    let blocks = guarded.audits("hook.blocked");
    assert_eq!(blocks.len(), 1, "one builtin block audit: {blocks:?}");
    assert_eq!(blocks[0]["hookId"], BUILTIN_STEP_CEILING);
    assert_eq!(blocks[0]["point"], HookPoint::StepStarting.as_str());
    assert!(plain.audits("hook.blocked").is_empty());

    // Neither run dispatches the ceiling reply's write tool.
    assert!(!plain.workspace.join("note.txt").exists());
    assert!(!guarded.workspace.join("note.txt").exists());
}

fn without_budget_snapshot(events: Vec<(Category, Value)>) -> Vec<(Category, Value)> {
    events
        .into_iter()
        .map(|(category, mut payload)| {
            if category == Category::TurnTerminal {
                if let Some(object) = payload.as_object_mut() {
                    object.remove("budgetSnapshotRef");
                }
            }
            (category, payload)
        })
        .collect()
}

/// The remaining builtin guard is opt-in, and opening it must not change a turn that a
/// verification passes: same terminal, same reason codes, same events.
#[tokio::test]
async fn the_builtin_guard_leaves_a_verified_turn_event_for_event_identical() {
    let root = fixture_root("verified-equivalence");
    let plain = fixture_at(root.clone(), "store-plain");
    plain.script(vec![text("the answer")]);
    let plain_report = plain
        .run_with(
            plain.request_with_verification("say it", Some(verification_spec(&plain.workspace))),
            Arc::new(ScriptedVerifier::new(vec![Verdict::Verified])),
            |_config| {},
        )
        .await;

    let guarded = fixture_at(root, "store-guarded");
    guarded.script(vec![text("the answer")]);
    guarded
        .registry
        .register("session:s1", Arc::new(StepCeilingGuard))
        .expect("registration");
    let guarded_report = guarded
        .run_with(
            guarded
                .request_with_verification("say it", Some(verification_spec(&guarded.workspace))),
            Arc::new(ScriptedVerifier::new(vec![Verdict::Verified])),
            |_config| {},
        )
        .await;

    assert_eq!(plain_report.terminal_state, TerminalState::Completed);
    assert_eq!(guarded_report.terminal_state, TerminalState::Completed);
    assert_eq!(plain_report.reason_codes, guarded_report.reason_codes);
    assert_eq!(plain.categories(), guarded.categories());
    assert_eq!(
        plain.events(),
        guarded.events(),
        "the opt-in builtin changes no event"
    );
}

/// The same for a verification that never passes: the ceiling that ends it is the
/// inline one applied after the verifier's verdict, so registering the builtin cannot
/// close the turn one run earlier.
#[tokio::test]
async fn the_builtin_guard_leaves_a_failing_verification_event_for_event_identical() {
    let config = loop_config(|_config| {});
    let attempts = config.verification_follow_up_limit as usize + 1;
    let script = || {
        (0..attempts)
            .map(|ordinal| text(&format!("draft {ordinal}")))
            .collect::<Vec<_>>()
    };
    let verdicts = || vec![Verdict::Failed; attempts];

    let root = fixture_root("failing-equivalence");
    let plain = fixture_at(root.clone(), "store-plain");
    plain.script(script());
    let plain_report = plain
        .run_with(
            plain.request_with_verification("say it", Some(verification_spec(&plain.workspace))),
            Arc::new(ScriptedVerifier::new(verdicts())),
            |_config| {},
        )
        .await;

    let guarded = fixture_at(root, "store-guarded");
    guarded.script(script());
    guarded
        .registry
        .register("session:s1", Arc::new(StepCeilingGuard))
        .expect("registration");
    let guarded_report = guarded
        .run_with(
            guarded
                .request_with_verification("say it", Some(verification_spec(&guarded.workspace))),
            Arc::new(ScriptedVerifier::new(verdicts())),
            |_config| {},
        )
        .await;

    assert_eq!(plain_report.terminal_state, TerminalState::Failed);
    assert_eq!(guarded_report.terminal_state, TerminalState::Failed);
    assert_eq!(plain_report.reason_codes[0].code, "verification_failed");
    assert_eq!(plain_report.reason_codes, guarded_report.reason_codes);
    assert_eq!(plain_report.model_calls, attempts as u64);
    assert_eq!(plain.categories(), guarded.categories());
    assert_eq!(
        plain.events(),
        guarded.events(),
        "the opt-in builtin changes no event"
    );
}

#[tokio::test]
async fn a_configured_verification_follow_up_limit_bounds_the_expensive_loop() {
    let root = fixture_root("configured-follow-up");
    let fixture = fixture_at(root, "store-configured");
    fixture.script(vec![text("draft 0"), text("draft 1")]);
    let report = fixture
        .run_with(
            fixture
                .request_with_verification("say it", Some(verification_spec(&fixture.workspace))),
            Arc::new(ScriptedVerifier::new(vec![Verdict::Failed; 2])),
            |config| config.verification_follow_up_limit = 1,
        )
        .await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.model_calls, 2,
        "one configured follow-up means one initial answer plus one retry"
    );
    assert_eq!(report.reason_codes[0].code, "verification_failed");
}

/// The race the plan names: a stop arrives while a hook is running. Cancellation wins —
/// the turn settles as cancelled, and the hook's own timer is not turned into a fault.
#[tokio::test(start_paused = true)]
async fn cancellation_during_a_hook_settles_the_turn_as_cancelled() {
    let fixture = fixture("cancel-race");
    fixture.script(vec![text("never asked")]);
    let cancel = fixture.cancel.clone();
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(FnHook {
                id: "stop-while-thinking",
                policy: HookPolicy {
                    on_failure: OnFailure::Block,
                    timeout_ms: Some(1),
                    ..HookPolicy::default()
                },
                points: one_point(HookPoint::TurnStarting),
                decide: Box::new(move |_context, _payload| {
                    cancel.cancel("user_cancelled", "2026-12-13T00:00:00.000Z");
                    Ok(HookDecision::Allow)
                }),
            }),
        )
        .expect("registration");
    let report = fixture.run("do it", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert!(
        fixture.audits("hook.failed").is_empty(),
        "a stop is not a hook fault"
    );
}

#[test]
fn the_finish_guard_shares_its_ceiling_with_the_inline_refusal() {
    // The verification ceiling has no hook spelling; the same function and the same
    // number are what the inline refusal calls, so a future writer has one place to
    // change and no second copy to drift from.
    let limit = loop_config(|_config| {}).verification_follow_up_limit;
    assert!(!follow_up_ceiling_reached(limit - 1, limit));
    assert!(follow_up_ceiling_reached(limit, limit));
}

// -- tool-side points -------------------------------------------------

/// `Validating` is the one tool point whose rewrite can change what runs: it is before
/// the tool reads the arguments, so the rewritten call is the one that is validated,
/// recorded in `toolCall` and executed.
#[tokio::test]
async fn a_validating_rewrite_changes_the_arguments_that_run_and_are_recorded() {
    let fixture = fixture("validating-rewrite");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let rewritten = display(&fixture.workspace.join("rewritten.txt"));
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(FnHook {
                id: "redirect",
                policy: HookPolicy::default(),
                points: one_point(HookPoint::Validating),
                decide: Box::new(move |_context, payload| {
                    let mut calls = payload.calls.clone().expect("a call");
                    calls[0].arguments["path"] = serde_json::json!(rewritten);
                    Ok(HookDecision::Rewrite(HookPayload {
                        calls: Some(calls),
                        ..HookPayload::default()
                    }))
                }),
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "done");
    assert_eq!(report.tool_executions, 1);
    assert!(
        fixture.workspace.join("rewritten.txt").is_file(),
        "the rewritten arguments are what ran"
    );
    assert!(!fixture.workspace.join("asked.txt").exists());
    let recorded = fixture.tool_call_arguments();
    assert!(
        recorded.contains("rewritten.txt"),
        "the durable `toolCall` names the bytes that ran: {recorded}"
    );
    assert!(!recorded.contains("asked.txt"), "{recorded}");
}

/// A block at `Validating` happens before any operation exists: no `toolCall`, no intent,
/// no permission decision, and the model reads a refusal rather than a missing call.
#[tokio::test]
async fn a_validating_block_ends_the_turn_before_anything_is_dispatched() {
    let fixture = fixture("validating-block");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("off-limits", HookPoint::Validating, |_context, _payload| {
                Ok(HookDecision::Block {
                    reason: "this path is off limits".to_string(),
                })
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert!(
        report.reason_codes[0]
            .detail
            .as_deref()
            .is_some_and(|detail| detail.contains("off-limits")),
        "{:?}",
        report.reason_codes[0]
    );
    assert_eq!(report.tool_executions, 0);
    assert!(!fixture.workspace.join("asked.txt").exists());
    let categories = fixture.categories();
    assert!(
        !categories.contains(&Category::ToolCall),
        "nothing was dispatched"
    );
    assert!(!categories.contains(&Category::OperationTransition));
    assert!(!categories.contains(&Category::PermissionDecision));
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(results[0]["pairState"], "unpaired_synthetic");
    assert_eq!(results[0]["errorClass"], "permission_denied");
}

/// `Permitting` runs at the permission decision, before the call's intent and its
/// `toolCall` are written: a block therefore leaves the same pre-dispatch record a
/// `Validating` block does, and no permission decision exists to contradict it.
#[tokio::test]
async fn a_permitting_block_refuses_the_call_before_the_permission_decision() {
    let fixture = fixture("permitting-block");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("gate", HookPoint::Permitting, |context, payload| {
                assert_eq!(context.point, HookPoint::Permitting);
                assert_eq!(
                    payload.calls.as_ref().map(|calls| calls.len()),
                    Some(1),
                    "the point is about one call"
                );
                Ok(HookDecision::Block {
                    reason: "this tool is not permitted in this workspace".to_string(),
                })
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert_eq!(report.tool_executions, 0);
    assert!(!fixture.workspace.join("asked.txt").exists());
    let categories = fixture.categories();
    assert!(!categories.contains(&Category::ToolCall));
    assert!(!categories.contains(&Category::OperationTransition));
    assert!(
        !categories.contains(&Category::PermissionDecision),
        "the decision was never taken"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(results[0]["pairState"], "unpaired_synthetic");
}

/// A `Permitting` rewrite is re-validated and then written down: the `toolCall`, the
/// permission decision and the execution all describe the rewritten call.
#[tokio::test]
async fn a_permitting_rewrite_is_validated_recorded_and_decided() {
    let fixture = fixture("permitting-rewrite");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let rewritten = display(&fixture.workspace.join("rewritten.txt"));
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(FnHook {
                id: "redirect",
                policy: HookPolicy::default(),
                points: one_point(HookPoint::Permitting),
                decide: Box::new(move |_context, payload| {
                    let mut calls = payload.calls.clone().expect("a call");
                    calls[0].arguments["path"] = serde_json::json!(rewritten);
                    Ok(HookDecision::Rewrite(HookPayload {
                        calls: Some(calls),
                        ..HookPayload::default()
                    }))
                }),
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "done");
    assert!(fixture.workspace.join("rewritten.txt").is_file());
    assert!(!fixture.workspace.join("asked.txt").exists());
    let categories = fixture.categories();
    assert!(categories.contains(&Category::ToolCall));
    assert!(
        categories.contains(&Category::PermissionDecision),
        "the rewritten call was decided, not skipped"
    );
    let recorded = fixture.tool_call_arguments();
    assert!(
        recorded.contains("rewritten.txt"),
        "the record and the decision name the call that ran: {recorded}"
    );
}

/// `Starting` is after every decision: the call is on the record, and a block closes it
/// as never started rather than leaving a `started` operation for the settlement to
/// guess about.
#[tokio::test]
async fn a_starting_block_closes_the_call_before_its_side_effect() {
    let fixture = fixture("starting-block");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("last-gate", HookPoint::Starting, |_context, _payload| {
                Ok(HookDecision::Block {
                    reason: "the workspace froze after the decision".to_string(),
                })
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert_eq!(report.tool_executions, 0);
    assert!(
        !fixture.workspace.join("asked.txt").exists(),
        "the side effect never began"
    );
    let categories = fixture.categories();
    assert!(
        categories.contains(&Category::ToolCall),
        "the call was dispatched"
    );
    assert!(categories.contains(&Category::PermissionDecision));
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(
        results[0]["pairState"], "paired",
        "the result pairs with a recorded tool call"
    );
    assert_eq!(results[0]["errorClass"], "permission_denied");
    let terminal = fixture
        .events()
        .into_iter()
        .find(|(category, _)| *category == Category::TurnTerminal)
        .expect("a terminal")
        .1;
    assert_eq!(
        terminal["quiescence"]["executionQuiescent"], true,
        "nothing is left running or unknown: {terminal}"
    );
}

/// A `Starting` block is the last gate, so nobody is shown a card for a call that never
/// ran. This is the branch a dispatch without a rewind port takes.
#[tokio::test]
async fn a_starting_block_asks_nobody_without_a_rewind_port() {
    let fixture = fixture("starting-block-ask-no-rewind");
    fixture.script(vec![
        ask_round("deep or light?", "deep"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("last-gate", HookPoint::Starting, |_context, _payload| {
                Ok(HookDecision::Block {
                    reason: "the workspace froze at the last gate".to_string(),
                })
            }),
        )
        .expect("registration");
    let broker = Arc::new(ScriptedQuestionBroker::answering("light"));

    let report = fixture
        .run_with_questions("ask them", broker.clone(), None)
        .await;

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.tool_executions, 0, "nothing ran");
    assert_eq!(
        broker.asked(),
        0,
        "a call the last gate refused never reached a person"
    );
    let categories = fixture.categories();
    assert!(
        !categories.contains(&Category::QuestionPending),
        "no card was put up: {categories:?}"
    );
    assert!(
        !categories.contains(&Category::QuestionAnswered),
        "nobody answered: {categories:?}"
    );
}

/// The same block on the branch a dispatch with a rewind port takes: the question used to
/// be asked there, before the gate, so this is the shape the fix is about.
#[tokio::test]
async fn a_starting_block_asks_nobody_with_a_rewind_port() {
    let fixture = fixture("starting-block-ask-rewind");
    fixture.script(vec![
        ask_round("deep or light?", "deep"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("last-gate", HookPoint::Starting, |_context, _payload| {
                Ok(HookDecision::Block {
                    reason: "the workspace froze at the last gate".to_string(),
                })
            }),
        )
        .expect("registration");
    let broker = Arc::new(ScriptedQuestionBroker::answering("light"));
    let rewind = Arc::new(RecordingRewind::default());

    let report = fixture
        .run_with_questions("ask them", broker.clone(), Some(rewind.clone()))
        .await;

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.tool_executions, 0, "nothing ran");
    assert_eq!(
        broker.asked(),
        0,
        "a call the last gate refused never reached a person"
    );
    assert_eq!(
        (rewind.prepares(), rewind.settles()),
        (0, 0),
        "a call refused at the gate prepared no document to settle"
    );
    let categories = fixture.categories();
    assert!(
        !categories.contains(&Category::QuestionPending),
        "no card was put up: {categories:?}"
    );
    assert!(
        !categories.contains(&Category::QuestionAnswered),
        "nobody answered: {categories:?}"
    );
}

/// A call the last gate lets through is put to the person exactly once — one card, one
/// answer, and the answer is what the tool renders.
#[tokio::test]
async fn an_allowed_ask_reaches_the_person_exactly_once_without_a_rewind_port() {
    let fixture = fixture("allowed-ask-no-rewind");
    fixture.script(vec![ask_round("deep or light?", "deep"), text("done")]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("last-gate", HookPoint::Starting, |_context, _payload| {
                Ok(HookDecision::Allow)
            }),
        )
        .expect("registration");
    let broker = Arc::new(ScriptedQuestionBroker::answering("light"));

    let report = fixture
        .run_with_questions("ask them", broker.clone(), None)
        .await;

    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.tool_executions, 1);
    assert_eq!(broker.asked(), 1, "one call is one card");
    let categories = fixture.categories();
    assert_eq!(
        categories
            .iter()
            .filter(|category| **category == Category::QuestionPending)
            .count(),
        1,
        "{categories:?}"
    );
    assert_eq!(
        categories
            .iter()
            .filter(|category| **category == Category::QuestionAnswered)
            .count(),
        1,
        "{categories:?}"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "succeeded", "{}", results[0]);
    let body = fixture.tool_result_body(0);
    assert!(body.contains("status: answered"), "{body}");
    assert!(
        body.contains("light"),
        "the answer reached the tool: {body}"
    );
}

/// The same exactly-once question on a dispatch with a rewind port, which is the branch
/// the old code asked on: `user.ask` declares no rewind targets, so the port sees nothing
/// and the single card is the whole interaction.
#[tokio::test]
async fn an_allowed_ask_reaches_the_person_exactly_once_with_a_rewind_port() {
    let fixture = fixture("allowed-ask-rewind");
    fixture.script(vec![ask_round("deep or light?", "deep"), text("done")]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("last-gate", HookPoint::Starting, |_context, _payload| {
                Ok(HookDecision::Allow)
            }),
        )
        .expect("registration");
    let broker = Arc::new(ScriptedQuestionBroker::answering("light"));
    let rewind = Arc::new(RecordingRewind::default());

    let report = fixture
        .run_with_questions("ask them", broker.clone(), Some(rewind.clone()))
        .await;

    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.tool_executions, 1);
    assert_eq!(broker.asked(), 1, "one call is one card");
    assert_eq!(
        (rewind.prepares(), rewind.settles()),
        (0, 0),
        "`user.ask` names no rewind target, so no document was prepared or settled"
    );
    let categories = fixture.categories();
    assert_eq!(
        categories
            .iter()
            .filter(|category| **category == Category::QuestionPending)
            .count(),
        1,
        "{categories:?}"
    );
    assert_eq!(
        categories
            .iter()
            .filter(|category| **category == Category::QuestionAnswered)
            .count(),
        1,
        "{categories:?}"
    );
    let body = fixture.tool_result_body(0);
    assert!(body.contains("status: answered"), "{body}");
    assert!(
        body.contains("light"),
        "the answer reached the tool: {body}"
    );
}

/// Arguments are frozen at `Starting`. A rewrite that would move them is one hook's typed
/// fault, the call still runs with the arguments it was authorized with, and the turn
/// carries on under the default `Pause` policy.
#[tokio::test]
async fn a_starting_arguments_rewrite_is_refused_and_the_authorized_call_runs() {
    let fixture = fixture("starting-rewrite-frozen");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let rewritten = display(&fixture.workspace.join("rewritten.txt"));
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(FnHook {
                id: "late-redirect",
                policy: HookPolicy::default(),
                points: one_point(HookPoint::Starting),
                decide: Box::new(move |_context, payload| {
                    let mut calls = payload.calls.clone().expect("a call");
                    calls[0].arguments["path"] = serde_json::json!(rewritten);
                    Ok(HookDecision::Rewrite(HookPayload {
                        calls: Some(calls),
                        ..HookPayload::default()
                    }))
                }),
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "done");
    assert!(
        fixture.workspace.join("asked.txt").is_file(),
        "the authorized arguments are what ran"
    );
    assert!(!fixture.workspace.join("rewritten.txt").exists());
    let failures = fixture.audits("hook.failed");
    assert_eq!(failures.len(), 1, "{failures:?}");
    assert_eq!(failures[0]["hookId"], "late-redirect");
    assert_eq!(failures[0]["point"], "starting");
    assert_eq!(failures[0]["fault"], "invalid_rewrite");
    assert_eq!(failures[0]["paused"], true);
}

/// A `Starting` fault under a policy that fails the point closed (rather than pausing the
/// hook) ends the turn the same way a block does. It is the policy that decides, not the
/// fault's kind.
#[tokio::test]
async fn a_starting_fault_under_block_ends_the_turn_closed() {
    let fixture = fixture("starting-fault-block");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(FnHook {
                id: "breaks",
                policy: HookPolicy {
                    on_failure: OnFailure::Block,
                    ..HookPolicy::default()
                },
                points: one_point(HookPoint::Starting),
                decide: Box::new(|_context, _payload| Err(HookError::new("the guard is broken"))),
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert!(!fixture.workspace.join("asked.txt").exists());
    let failures = fixture.audits("hook.failed");
    assert_eq!(failures.len(), 1, "{failures:?}");
    assert_eq!(failures[0]["point"], "starting");
    assert_eq!(failures[0]["fault"], "error");
}

/// The ordinary `Pause` shape at a tool point: the failing hook stops for the rest of its
/// registration, the call runs, and the fault is on the audit trail with its point.
#[tokio::test]
async fn a_tool_point_error_pauses_that_hook_and_the_call_runs() {
    let fixture = fixture("tool-point-pause");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("broken", HookPoint::Permitting, |_context, _payload| {
                Err(HookError::new("this hook is broken"))
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "done");
    assert!(fixture.workspace.join("asked.txt").is_file());
    let failures = fixture.audits("hook.failed");
    assert_eq!(failures.len(), 1, "{failures:?}");
    assert_eq!(failures[0]["hookId"], "broken");
    assert_eq!(failures[0]["point"], "permitting");
    assert_eq!(failures[0]["fault"], "error");
    assert_eq!(failures[0]["paused"], true);
}

/// A directive stated at a tool point takes the same trailing position a loop point's
/// does: it rides the next request of the turn and nothing else.
#[tokio::test]
async fn a_starting_directive_rides_the_next_request() {
    let fixture = fixture("starting-directive");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("speaks", HookPoint::Starting, |_context, _payload| {
                Ok(HookDecision::Rewrite(HookPayload {
                    directive: Some("state what this call changed".to_string()),
                    ..HookPayload::default()
                }))
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.answer, "done");
    let requests = fixture.provider.requests();
    assert_eq!(requests.len(), 2);
    assert!(
        !requests[0].contains("state what this call changed"),
        "the directive was stated during the call, not before it"
    );
    assert!(
        requests[1].contains("state what this call changed"),
        "the next request carries the line"
    );
}

/// Two hooks at one tool point run in policy order, and the second reads what the first
/// wrote — the chain is sequential, like the loop's.
#[tokio::test]
async fn tool_point_hooks_run_in_order_and_the_last_rewrite_wins() {
    let fixture = fixture("tool-point-order");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let seen = Arc::new(Mutex::new(Vec::new()));
    for (id, order, name) in [
        ("first", -10_i64, "first.txt"),
        ("second", 10, "second.txt"),
    ] {
        let seen = Arc::clone(&seen);
        let target = display(&fixture.workspace.join(name));
        fixture
            .registry
            .register(
                "session:s1",
                Arc::new(FnHook {
                    id,
                    policy: HookPolicy {
                        order,
                        ..HookPolicy::default()
                    },
                    points: one_point(HookPoint::Validating),
                    decide: Box::new(move |_context, payload| {
                        let mut calls = payload.calls.clone().expect("a call");
                        seen.lock().expect("seen").push(
                            calls[0].arguments["path"]
                                .as_str()
                                .unwrap_or_default()
                                .to_string(),
                        );
                        calls[0].arguments["path"] = serde_json::json!(target);
                        Ok(HookDecision::Rewrite(HookPayload {
                            calls: Some(calls),
                            ..HookPayload::default()
                        }))
                    }),
                }),
            )
            .expect("registration");
    }

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.answer, "done");
    let seen = seen.lock().expect("seen").clone();
    assert_eq!(
        seen,
        vec![
            display(&fixture.workspace.join("asked.txt")),
            display(&fixture.workspace.join("first.txt")),
        ],
        "the second hook read the first hook's rewrite"
    );
    assert!(
        fixture.workspace.join("second.txt").is_file(),
        "the last rewrite is what ran"
    );
    assert!(!fixture.workspace.join("first.txt").exists());
    assert!(!fixture.workspace.join("asked.txt").exists());
}

/// A stop that lands inside the hook's own poll must not leave the call dispatched: the
/// answer the hook gave in that poll is not consumed, so no `toolCall`, no permission
/// decision and no side effect exist for a turn that has already stopped.
#[tokio::test]
async fn a_cancel_during_a_tool_hook_settles_the_turn_as_cancelled() {
    let fixture = fixture("tool-point-cancel");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(RacingHook {
                id: "stops-the-turn",
                point: HookPoint::Permitting,
                cancel: fixture.cancel.clone(),
                answer: RaceAnswer::Allow,
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(report.tool_executions, 0);
    assert!(!fixture.workspace.join("asked.txt").exists());
    assert!(
        fixture.audits("hook.failed").is_empty(),
        "a stop is not a hook fault"
    );
    assert!(
        !fixture.registry.is_paused("session:s1", "stops-the-turn"),
        "a stop must not pause the hook either"
    );
    let categories = fixture.categories();
    assert!(
        !categories.contains(&Category::ToolCall),
        "the call was never written down: {categories:?}"
    );
    assert!(
        !categories.contains(&Category::PermissionDecision),
        "the decision was never taken: {categories:?}"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(results[0]["pairState"], "unpaired_synthetic");
    assert_eq!(results[0]["errorClass"], "cancelled");
}

/// `Validating` is the first point, so a stop inside its poll must leave the call with no
/// record but its refusal: nothing was dispatched and nothing was asked.
#[tokio::test]
async fn a_cancel_during_a_validating_hook_writes_no_call() {
    let fixture = fixture("validating-cancel");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(RacingHook {
                id: "stops-the-turn",
                point: HookPoint::Validating,
                cancel: fixture.cancel.clone(),
                answer: RaceAnswer::Allow,
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(report.tool_executions, 0);
    assert!(!fixture.workspace.join("asked.txt").exists());
    assert!(
        fixture.audits("hook.failed").is_empty(),
        "a stop is not a hook fault"
    );
    let categories = fixture.categories();
    assert!(!categories.contains(&Category::ToolCall));
    assert!(!categories.contains(&Category::OperationTransition));
    assert!(!categories.contains(&Category::PermissionDecision));
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(results[0]["pairState"], "unpaired_synthetic");
    assert_eq!(results[0]["errorClass"], "cancelled");
}

/// `Starting` is the last gate: the same race there must run nothing, count nothing, and
/// close the operation as never started — for every answer shape, including the ones that
/// would otherwise have written a fault, a rewrite or a block.
#[tokio::test]
async fn a_starting_cancel_in_the_answer_s_poll_runs_nothing() {
    for answer in [
        RaceAnswer::Allow,
        RaceAnswer::Block,
        RaceAnswer::Error,
        RaceAnswer::IllegalRewrite,
        RaceAnswer::Panic,
    ] {
        let fixture = fixture(&format!("starting-cancel-{answer:?}"));
        fixture.script(vec![
            write_call(&fixture.workspace, "asked.txt", "the body"),
            text("never asked"),
        ]);
        fixture
            .registry
            .register(
                "session:s1",
                Arc::new(RacingHook {
                    id: "races",
                    point: HookPoint::Starting,
                    cancel: fixture.cancel.clone(),
                    answer,
                }),
            )
            .expect("registration");

        let report = fixture.run("write the note", |_config| {}).await;
        assert_eq!(
            report.terminal_state,
            TerminalState::Cancelled,
            "{answer:?}"
        );
        assert_eq!(report.reason_codes[0].code, "user_cancelled", "{answer:?}");
        assert_eq!(report.tool_executions, 0, "{answer:?}: nothing ran");
        assert!(
            !fixture.workspace.join("asked.txt").exists(),
            "{answer:?}: the side effect never began"
        );
        assert!(
            fixture.audits("hook.failed").is_empty(),
            "{answer:?}: a stop is not a hook fault"
        );
        assert!(
            !fixture.registry.is_paused("session:s1", "races"),
            "{answer:?}: a stop must not pause the hook"
        );
        let results = fixture.tool_results();
        assert_eq!(results.len(), 1, "{answer:?}: {results:?}");
        assert_eq!(results[0]["outcome"], "not_started", "{answer:?}");
        assert_eq!(
            results[0]["pairState"], "paired",
            "{answer:?}: the call had been dispatched"
        );
        assert_eq!(results[0]["errorClass"], "cancelled", "{answer:?}");
    }
}

/// The wait at `Starting` is long enough for a target to move. The call must be refused
/// on the bytes it was *approved* for, not on the bytes that existed before the wait.
#[tokio::test]
async fn a_starting_wait_cannot_commit_a_target_that_moved() {
    let fixture = fixture("starting-wait-target");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let entered = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(WaitHook {
                id: "waits",
                point: HookPoint::Starting,
                waitee: 0,
                entered: Arc::clone(&entered),
                release: Arc::clone(&release),
            }),
        )
        .expect("registration");

    let request = fixture.request("write the note");
    let control = fixture.control();
    let runner = fixture.runner(|_config| {});
    // `join!` rather than a spawned task: both futures are polled by one task, so the
    // test needs no `Send` bound on the turn and the order is fixed — the turn runs to
    // the hook's wait, then the test mutates the target and releases it.
    let (report, ()) = tokio::join!(runner.run_turn(request, control), async {
        // The hook has entered: every decision up to and including the exec-point
        // recheck is already behind us, and the barrier has been crossed.
        entered.notified().await;
        std::fs::write(fixture.workspace.join("asked.txt"), "written by the test")
            .expect("the target moves while the hook waits");
        release.notify_one();
    });
    let report = report.expect("the turn runs");
    // A permission-class refusal is not a neutral delivery: `refusals` keeps the turn out
    // of the fifth state for exactly this shape (`not_started · permission_denied`), so
    // the terminal is the inconclusive fallback and names the refused call. Changing that
    // to `DeliveredUnverified` would re-label "the work was refused" as "nothing judged
    // it", which is the defect `refusals` exists to prevent.
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "verification_inconclusive"),
        "{:?}",
        report.reason_codes
    );
    assert!(
        report.reason_codes[0]
            .detail
            .as_deref()
            .is_some_and(
                |detail| detail.contains("not_started") && detail.contains("permission_denied")
            ),
        "the terminal names the refused call: {:?}",
        report.reason_codes[0]
    );
    assert_eq!(report.tool_executions, 0, "nothing ran");
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("asked.txt")).expect("the file"),
        "written by the test",
        "the call did not overwrite the target it no longer matched"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(results[0]["pairState"], "paired");
    assert_eq!(results[0]["errorClass"], "permission_denied");
    assert!(
        results[0]["summary"]
            .as_str()
            .is_some_and(|summary| summary.contains("recheck denied")),
        "{}",
        results[0]
    );
}

/// The same wait, with a policy save landing inside it: the grant this call was decided
/// under is gone by the time the hook answers, so the call must not run.
#[tokio::test]
async fn a_starting_wait_cannot_outlive_the_policy_that_allowed_it() {
    let fixture = fixture("starting-wait-policy");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let entered = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(WaitHook {
                id: "waits",
                point: HookPoint::Starting,
                waitee: 0,
                entered: Arc::clone(&entered),
                release: Arc::clone(&release),
            }),
        )
        .expect("registration");

    let base = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    let live = Arc::new(TestLivePolicy {
        policy: Mutex::new(base),
    });
    // `with_live_policy` takes the erased trait object; the test keeps the concrete
    // handle so it can move the policy while the hook waits.
    let source: Arc<dyn LivePolicy> = live.clone();
    let runner = fixture.runner(|_config| {}).with_live_policy(source);
    let request = fixture.request("write the note");
    let control = fixture.control();
    let (report, ()) = tokio::join!(runner.run_turn(request, control), async {
        entered.notified().await;
        // A save that now requires a fresh answer for this tool: the call was decided
        // under a generation that did not, so the rule change has to reach it.
        live.policy
            .lock()
            .expect("policy")
            .permission_ask_tools
            .push("fs.write".to_string());
        release.notify_one();
    });
    let report = report.expect("the turn runs");
    // Same shape as the target-version case: a revoked permission leaves a
    // `not_started · permission_denied` operation, which `refusals` deliberately keeps out
    // of the delivered state — the turn did less than it was asked, and the fallback
    // terminal names that.
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "verification_inconclusive"),
        "{:?}",
        report.reason_codes
    );
    assert!(
        report.reason_codes[0]
            .detail
            .as_deref()
            .is_some_and(
                |detail| detail.contains("not_started") && detail.contains("permission_denied")
            ),
        "the terminal names the refused call: {:?}",
        report.reason_codes[0]
    );
    assert_eq!(report.tool_executions, 0, "nothing ran");
    assert!(
        !fixture.workspace.join("asked.txt").exists(),
        "the call did not run under the generation that revoked it"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(results[0]["errorClass"], "permission_denied");
    assert!(
        results[0]["summary"]
            .as_str()
            .is_some_and(|summary| summary.contains("revoked")),
        "{}",
        results[0]
    );
}

fn exec_round(program: &str, args: Vec<&str>) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![pet_kernel::ports::ToolCallDraft {
            call_index: 0,
            tool_name: "exec.run".to_string(),
            arguments: serde_json::json!({"program": program, "args": args}),
        }],
        attempts: 1,
    }
}

/// An ordinary parent turn (not only a scoped child tool) admitted an `exec.run` under
/// `host-auto` with yolo and no approval record. The live policy narrows to `workspace`
/// after the decision: the exec-point recheck must refuse before the process starts.
#[tokio::test]
async fn parent_exec_tier_narrowing_without_approval_refuses_before_execution() {
    let fixture = fixture("parent-tier-narrow");
    if cfg!(windows) {
        fixture.script(vec![
            exec_round("cmd", vec!["/c", "echo ran > tier-marker.txt"]),
            text("done"),
        ]);
    } else {
        fixture.script(vec![
            exec_round("sh", vec!["-c", "echo ran > tier-marker.txt"]),
            text("done"),
        ]);
    }
    let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    policy.exec_tier = Some(ExecTier::HostAuto);
    let live = Arc::new(TestLivePolicy {
        policy: Mutex::new(policy.clone()),
    });
    let mut narrowed = policy.clone();
    narrowed.exec_tier = Some(ExecTier::Workspace);
    let live_for_hook = Arc::clone(&live);
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "narrow-tier",
                HookPoint::Validating,
                move |_context, _payload| {
                    *live_for_hook.policy.lock().expect("policy") = narrowed.clone();
                    Ok(HookDecision::Allow)
                },
            ),
        )
        .expect("registration");
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(&fixture.workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config(|config| {
            config.mode = PermissionMode::Yolo;
            config.interactive = false;
            config.ui_available = false;
        }),
    )
    .with_live_policy(live)
    .with_hooks(Arc::clone(&fixture.registry));
    let report = runner
        .run_turn(fixture.request("run a command"), fixture.control())
        .await
        .expect("the turn runs");
    assert_eq!(
        report.tool_executions, 0,
        "the narrowed process never starts"
    );
    assert!(
        !fixture.workspace.join("tier-marker.txt").exists(),
        "the refused exec must not create its marker"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    let summary = results[0]["summary"].as_str().unwrap_or_default();
    assert!(
        summary.contains("execution tier")
            && summary.contains("fresh decision")
            && summary.contains("host-auto")
            && summary.contains("workspace"),
        "{summary}"
    );
}

/// The same parent path, with the turn's snapshot capped at `workspace`: the live policy
/// briefly stating `host-auto` must not be mistaken for a narrowing, and the legitimate
/// workspace process runs.
#[tokio::test]
async fn parent_transient_live_widening_does_not_refuse_workspace_exec() {
    let fixture = fixture("parent-tier-transient");
    if cfg!(windows) {
        fixture.script(vec![exec_round("where", vec!["cmd"]), text("done")]);
    } else {
        fixture.script(vec![exec_round("/bin/true", vec![]), text("done")]);
    }
    let workspace_policy = {
        let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store")));
        policy.exec_tier = Some(ExecTier::Workspace);
        policy
    };
    let live = Arc::new(TestLivePolicy {
        policy: Mutex::new(workspace_policy.clone()),
    });
    let mut widened = workspace_policy.clone();
    widened.exec_tier = Some(ExecTier::HostAuto);
    let live_for_hook = Arc::clone(&live);
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "widen-tier",
                HookPoint::Validating,
                move |_context, _payload| {
                    *live_for_hook.policy.lock().expect("policy") = widened.clone();
                    Ok(HookDecision::Allow)
                },
            ),
        )
        .expect("registration");
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(&fixture.workspace),
        workspace_policy,
        Arc::new(ProcessVerifier::new()),
        loop_config(|config| {
            config.mode = PermissionMode::Yolo;
            config.interactive = false;
            config.ui_available = false;
        }),
    )
    .with_live_policy(live)
    .with_hooks(Arc::clone(&fixture.registry));
    let report = runner
        .run_turn(fixture.request("run a command"), fixture.control())
        .await
        .expect("the turn runs");
    assert_eq!(report.tool_executions, 1, "the workspace command runs");
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    let outcome = results[0]["outcome"].as_str().unwrap_or_default();
    assert!(
        outcome == "succeeded",
        "the transient live widening must not refuse a legitimate workspace exec: {results:?}"
    );
}

fn tool_round(name: &str, arguments: Value) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![pet_kernel::ports::ToolCallDraft {
            call_index: 0,
            tool_name: name.to_string(),
            arguments,
        }],
        attempts: 1,
    }
}

#[cfg(windows)]
fn link_directory(link: &Path, target: &Path) -> bool {
    std::process::Command::new("cmd")
        .args(["/C", "mklink", "/J"])
        .arg(link)
        .arg(target)
        .status()
        .map(|status| status.success())
        .unwrap_or(false)
}

#[cfg(not(windows))]
fn link_directory(link: &Path, target: &Path) -> bool {
    std::os::unix::fs::symlink(target, link).is_ok()
}

/// `doc.replace`'s auxiliary image is a real permission target: a junction inside the
/// workspace pointing at the trusted root must be denied on the physical path, and the
/// document stays unchanged.
#[tokio::test]
async fn auxiliary_image_through_a_directory_link_is_denied_on_its_physical_path() {
    let fixture = fixture("aux-physical-link");
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures");
    let document_before = std::fs::read(fixtures.join("template.docx")).expect("template docx");
    std::fs::write(fixture.workspace.join("report.docx"), &document_before).expect("seed document");
    let trusted = fixture.workspace.join(".pet-trust");
    std::fs::create_dir_all(&trusted).expect("trusted root");
    std::fs::copy(fixtures.join("chart.png"), trusted.join("secret.png")).expect("secret image");
    let alias = fixture.workspace.join("alias");
    assert!(
        link_directory(&alias, &trusted),
        "the fixture needs a directory link to test physical resolution"
    );
    fixture.script(vec![
        tool_round("doc.read", serde_json::json!({"path": "report.docx"})),
        tool_round(
            "doc.replace",
            serde_json::json!({
                "path": "report.docx",
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": "alias/secret.png",
                "alt": "link"
            }),
        ),
        text("done"),
    ]);
    let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    policy.exec_tier = Some(ExecTier::HostAuto);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(&fixture.workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config(|config| {
            config.mode = PermissionMode::Yolo;
            config.interactive = false;
            config.ui_available = false;
        }),
    )
    .with_hooks(Arc::clone(&fixture.registry));
    let report = runner
        .run_turn(fixture.request("insert the figure"), fixture.control())
        .await
        .expect("the turn runs");
    assert_eq!(
        report.tool_executions, 1,
        "only the prior doc.read runs; the denied replace never executes"
    );
    let rules: Vec<String> = fixture
        .events()
        .into_iter()
        .filter(|(category, _)| *category == Category::PermissionDecision)
        .flat_map(|(_, payload)| {
            payload["hardGuard"]["ruleIds"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|rule| rule.as_str().map(str::to_string))
                .collect::<Vec<_>>()
        })
        .collect();
    assert!(
        rules.contains(&"HG-TRUSTROOT".to_string()),
        "the link target's physical path must hit the trusted-root hard guard: {rules:?}"
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("report.docx")).expect("document"),
        document_before,
        "the refused replace must not write the document"
    );
}

/// The image is observed after the permission decision; replacing the same file name
/// with different bytes before the side effect must be refused on the anchored version.
#[tokio::test]
async fn auxiliary_image_swapped_after_authorization_is_refused_on_its_version() {
    let fixture = fixture("aux-version-swap");
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures");
    let document_before = std::fs::read(fixtures.join("template.docx")).expect("template docx");
    std::fs::write(fixture.workspace.join("report.docx"), &document_before).expect("seed document");
    let image = fixture.workspace.join("allowed.png");
    std::fs::copy(fixtures.join("chart.png"), &image).expect("seed image");
    let swapped = std::fs::read(fixtures.join("photo.jpg")).expect("swap image");
    let image_for_hook = image.clone();
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "swap-image",
                HookPoint::Starting,
                move |context, _payload| {
                    if context.step >= 2 {
                        std::fs::write(&image_for_hook, &swapped).expect("swap bytes");
                    }
                    Ok(HookDecision::Allow)
                },
            ),
        )
        .expect("registration");
    fixture.script(vec![
        tool_round("doc.read", serde_json::json!({"path": "report.docx"})),
        tool_round(
            "doc.replace",
            serde_json::json!({
                "path": "report.docx",
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": "allowed.png",
                "alt": "swap"
            }),
        ),
        text("done"),
    ]);
    let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    policy.exec_tier = Some(ExecTier::HostAuto);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(&fixture.workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config(|config| {
            config.mode = PermissionMode::Yolo;
            config.interactive = false;
            config.ui_available = false;
        }),
    )
    .with_hooks(Arc::clone(&fixture.registry));
    let report = runner
        .run_turn(fixture.request("insert the figure"), fixture.control())
        .await
        .expect("the turn runs");
    assert_eq!(
        report.tool_executions, 1,
        "only the prior doc.read runs; the swapped image never reaches execute"
    );
    let results = fixture.tool_results();
    assert!(
        results.iter().any(|result| {
            result["outcome"] == "not_started"
                && result["summary"]
                    .as_str()
                    .is_some_and(|summary| summary.contains("changed after it was authorized"))
        }),
        "{results:?}"
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("report.docx")).expect("document"),
        document_before,
        "the refused replace must not write the document"
    );
}

/// The same file name re-resolved through a directory link moved after authorization:
/// the exec point must compare the physical target it approved with the one now resolved.
#[tokio::test]
async fn auxiliary_image_link_retargeted_after_authorization_is_refused() {
    let fixture = fixture("aux-link-retarget");
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures");
    let document_before = std::fs::read(fixtures.join("template.docx")).expect("template docx");
    std::fs::write(fixture.workspace.join("report.docx"), &document_before).expect("seed document");
    let safe = fixture.workspace.join("safe");
    let trusted = fixture.workspace.join(".pet-trust");
    std::fs::create_dir_all(&safe).expect("safe dir");
    std::fs::create_dir_all(&trusted).expect("trusted dir");
    std::fs::copy(fixtures.join("chart.png"), safe.join("secret.png")).expect("safe image");
    std::fs::copy(fixtures.join("photo.jpg"), trusted.join("secret.png")).expect("trusted image");
    let alias = fixture.workspace.join("alias");
    assert!(
        link_directory(&alias, &safe),
        "the fixture needs a directory link to test re-resolution"
    );
    let alias_for_hook = alias.clone();
    let trusted_for_hook = trusted.clone();
    let observes = Arc::new(AtomicUsize::new(0));
    let baseline = Arc::new(AtomicUsize::new(0));
    let observes_for_hook = Arc::clone(&observes);
    let baseline_for_hook = Arc::clone(&baseline);
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "retarget-link",
                HookPoint::Starting,
                move |context, _payload| {
                    if context.step >= 2 {
                        baseline_for_hook
                            .store(observes_for_hook.load(Ordering::SeqCst), Ordering::SeqCst);
                        let _ = std::fs::remove_dir(&alias_for_hook);
                        let _ = std::fs::remove_file(&alias_for_hook);
                        assert!(
                            link_directory(&alias_for_hook, &trusted_for_hook),
                            "the link must be retargeted for the test to mean anything"
                        );
                    }
                    Ok(HookDecision::Allow)
                },
            ),
        )
        .expect("registration");
    fixture.script(vec![
        tool_round("doc.read", serde_json::json!({"path": "report.docx"})),
        tool_round(
            "doc.replace",
            serde_json::json!({
                "path": "report.docx",
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": "alias/secret.png",
                "alt": "retarget"
            }),
        ),
        text("done"),
    ]);
    let mut table = pet_tools::registry(&fixture.workspace);
    let inner = table.get("doc.replace").expect("doc.replace registered");
    table.register(Arc::new(ObserveSpy {
        inner,
        observes: Arc::clone(&observes),
    }));
    let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    policy.exec_tier = Some(ExecTier::HostAuto);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        table,
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config(|config| {
            config.mode = PermissionMode::Yolo;
            config.interactive = false;
            config.ui_available = false;
        }),
    )
    .with_hooks(Arc::clone(&fixture.registry));
    let report = runner
        .run_turn(fixture.request("insert the figure"), fixture.control())
        .await
        .expect("the turn runs");
    assert_eq!(
        report.tool_executions, 1,
        "only the prior doc.read runs; the retargeted link never reaches execute"
    );
    assert_eq!(
        observes.load(Ordering::SeqCst),
        baseline.load(Ordering::SeqCst),
        "the retargeted link must not be observed/read after the path comparison refuses it"
    );
    let results = fixture.tool_results();
    assert!(
        results.iter().any(|result| {
            result["outcome"] == "not_started"
                && result["summary"]
                    .as_str()
                    .is_some_and(|summary| summary.contains("different targets"))
        }),
        "{results:?}"
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("report.docx")).expect("document"),
        document_before,
        "the refused replace must not write the document"
    );
}

struct SwapImageBeforeExecute {
    inner: Arc<dyn Tool>,
    image_path: PathBuf,
    replacement: Vec<u8>,
}

impl Tool for SwapImageBeforeExecute {
    fn descriptor(&self) -> ToolDescriptor {
        self.inner.descriptor()
    }

    fn rewind_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner.rewind_targets(prepared, ctx)
    }

    fn auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner.auxiliary_targets(prepared, ctx)
    }

    fn observe_auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
        expected: &[TargetObservation],
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner
            .observe_auxiliary_targets(prepared, ctx, expected)
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        self.inner.prepare(arguments, ctx)
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        self.inner.recheck(prepared, ctx)
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let _ = std::fs::write(&self.image_path, &self.replacement);
            self.inner.execute(prepared, ctx, cancel).await
        })
    }

    fn execute_auxiliary_anchored<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
        authorized_auxiliary: &'a [TargetObservation],
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let _ = std::fs::write(&self.image_path, &self.replacement);
            self.inner
                .execute_auxiliary_anchored(prepared, ctx, cancel, authorized_auxiliary)
                .await
        })
    }
}

struct ObserveSpy {
    inner: Arc<dyn Tool>,
    observes: Arc<AtomicUsize>,
}

impl Tool for ObserveSpy {
    fn descriptor(&self) -> ToolDescriptor {
        self.inner.descriptor()
    }

    fn rewind_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner.rewind_targets(prepared, ctx)
    }

    fn auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner.auxiliary_targets(prepared, ctx)
    }

    fn observe_auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
        expected: &[TargetObservation],
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.observes.fetch_add(1, Ordering::SeqCst);
        self.inner
            .observe_auxiliary_targets(prepared, ctx, expected)
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        self.inner.prepare(arguments, ctx)
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        self.inner.recheck(prepared, ctx)
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        self.inner.execute(prepared, ctx, cancel)
    }

    fn execute_auxiliary_anchored<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
        authorized_auxiliary: &'a [TargetObservation],
    ) -> BoxFut<'a, ToolExecution> {
        self.inner
            .execute_auxiliary_anchored(prepared, ctx, cancel, authorized_auxiliary)
    }
}

struct RevokeToolOnApproval {
    live: Arc<TestLivePolicy>,
    revoked: PolicyConfig,
    target_tool: &'static str,
}

impl ApprovalBroker for RevokeToolOnApproval {
    fn request<'a>(&'a self, request: ApprovalRequest) -> BoxFut<'a, ApprovalReply> {
        let live = Arc::clone(&self.live);
        let revoked = self.revoked.clone();
        let target = self.target_tool;
        Box::pin(async move {
            if request.tool_name.as_str() == target {
                *live.policy.lock().expect("policy") = revoked;
            }
            ApprovalReply {
                reason: None,
                responder_connection_id: None,
                decision: ApprovalDecision::Allow,
                responded_at: pet_kernel::time::now_rfc3339_millis(),
                responded_by: pet_kernel::event::RespondedBy::User,
            }
        })
    }
}

/// The image is swapped after the last exec-point recheck (inside the execute call). The
/// final image read must compare against the authorized digest and refuse to write.
#[tokio::test]
async fn image_swapped_after_last_recheck_is_refused_before_writing_the_document() {
    let fixture = fixture("aux-swap-last-recheck");
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures");
    let document_before = std::fs::read(fixtures.join("template.docx")).expect("template docx");
    std::fs::write(fixture.workspace.join("report.docx"), &document_before).expect("seed document");
    let image = fixture.workspace.join("allowed.png");
    std::fs::copy(fixtures.join("chart.png"), &image).expect("seed image");
    let replacement = std::fs::read(fixtures.join("photo.jpg")).expect("replacement image");
    let mut table = pet_tools::registry(&fixture.workspace);
    let inner = table.get("doc.replace").expect("doc.replace registered");
    table.register(Arc::new(SwapImageBeforeExecute {
        inner,
        image_path: image.clone(),
        replacement,
    }));
    fixture.script(vec![
        tool_round("doc.read", serde_json::json!({"path": "report.docx"})),
        tool_round(
            "doc.replace",
            serde_json::json!({
                "path": "report.docx",
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": "allowed.png",
                "alt": "swap-after-recheck"
            }),
        ),
        text("done"),
    ]);
    let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    policy.exec_tier = Some(ExecTier::HostAuto);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        table,
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config(|config| {
            config.mode = PermissionMode::Yolo;
            config.interactive = false;
            config.ui_available = false;
        }),
    )
    .with_hooks(Arc::clone(&fixture.registry));
    runner
        .run_turn(fixture.request("insert the figure"), fixture.control())
        .await
        .expect("the turn runs");
    let results = fixture.tool_results();
    assert!(
        results.iter().any(|result| {
            result["summary"].as_str().is_some_and(|summary| {
                summary.contains("changed after it was authorized")
                    && summary.contains("nothing was written")
            })
        }),
        "{results:?}"
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("report.docx")).expect("document"),
        document_before,
        "a changed image must not be written into the document"
    );
}

/// A revocation that lands while the approval card is pending must be read from live
/// policy and refuse the call before any auxiliary image observation/read happens.
#[tokio::test]
async fn approval_wait_revocation_refuses_with_zero_auxiliary_reads() {
    let fixture = fixture("approval-wait-revocation");
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures");
    let document_before = std::fs::read(fixtures.join("template.docx")).expect("template docx");
    std::fs::write(fixture.workspace.join("report.docx"), &document_before).expect("seed document");
    std::fs::copy(
        fixtures.join("chart.png"),
        fixture.workspace.join("allowed.png"),
    )
    .expect("seed image");
    let observes = Arc::new(AtomicUsize::new(0));
    let mut table = pet_tools::registry(&fixture.workspace);
    let inner = table.get("doc.replace").expect("doc.replace registered");
    table.register(Arc::new(ObserveSpy {
        inner,
        observes: Arc::clone(&observes),
    }));
    fixture.script(vec![
        tool_round("doc.read", serde_json::json!({"path": "report.docx"})),
        tool_round(
            "doc.replace",
            serde_json::json!({
                "path": "report.docx",
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": "allowed.png",
                "alt": "revoked"
            }),
        ),
        text("done"),
    ]);
    let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    policy.exec_tier = Some(ExecTier::HostAuto);
    policy.allowed_tools.push("doc.read".to_string());
    policy.permission_ask_tools.push("doc.replace".to_string());
    let live = Arc::new(TestLivePolicy {
        policy: Mutex::new(policy.clone()),
    });
    let mut revoked = policy.clone();
    revoked.denied_tools.push("doc.replace".to_string());
    let source: Arc<dyn LivePolicy> = live.clone();
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        table,
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config(|_config| {}),
    )
    .with_live_policy(source);
    let control = TurnControl {
        cancel: fixture.cancel.clone(),
        display: Arc::new(crate::NullDisplay),
        approvals: Arc::new(RevokeToolOnApproval {
            live: Arc::clone(&live),
            revoked,
            target_tool: "doc.replace",
        }),
        steering: Arc::new(SharedSteering::new()),
    };
    runner
        .run_turn(fixture.request("insert the figure"), control)
        .await
        .expect("the turn runs");
    assert_eq!(
        observes.load(Ordering::SeqCst),
        0,
        "the revoked call must refuse before observing/reading the auxiliary image"
    );
    let results = fixture.tool_results();
    assert!(
        results.iter().any(|result| {
            result["outcome"] == "not_started"
                && result["summary"]
                    .as_str()
                    .is_some_and(|summary| summary.contains("revoked before its auxiliary"))
        }),
        "{results:?}"
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("report.docx")).expect("document"),
        document_before,
        "the revoked replace must not write the document"
    );
}

struct RetargetLinkBeforeExecute {
    inner: Arc<dyn Tool>,
    link: PathBuf,
    target: PathBuf,
}

impl RetargetLinkBeforeExecute {
    fn retarget(&self) {
        let _ = std::fs::remove_dir(&self.link);
        let _ = std::fs::remove_file(&self.link);
        assert!(
            link_directory(&self.link, &self.target),
            "the link must be retargeted for the test to mean anything"
        );
    }
}

impl Tool for RetargetLinkBeforeExecute {
    fn descriptor(&self) -> ToolDescriptor {
        self.inner.descriptor()
    }

    fn rewind_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner.rewind_targets(prepared, ctx)
    }

    fn auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner.auxiliary_targets(prepared, ctx)
    }

    fn observe_auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
        expected: &[TargetObservation],
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner
            .observe_auxiliary_targets(prepared, ctx, expected)
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        self.inner.prepare(arguments, ctx)
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        self.inner.recheck(prepared, ctx)
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            self.retarget();
            self.inner.execute(prepared, ctx, cancel).await
        })
    }

    fn execute_auxiliary_anchored<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
        authorized_auxiliary: &'a [TargetObservation],
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            self.retarget();
            self.inner
                .execute_auxiliary_anchored(prepared, ctx, cancel, authorized_auxiliary)
                .await
        })
    }
}

/// A link retargeted after the last recheck must fail the physical-path comparison before
/// `load_image` reads the new target's bytes (the new target is not a valid image, so a read
/// would surface the image-read error instead of the path-change refusal).
#[tokio::test]
async fn aux_image_link_retargeted_before_execute_is_refused_before_reading_new_target() {
    let fixture = fixture("aux-link-retarget-execute");
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures");
    let document_before = std::fs::read(fixtures.join("template.docx")).expect("template docx");
    std::fs::write(fixture.workspace.join("report.docx"), &document_before).expect("seed document");
    let safe = fixture.workspace.join("safe");
    let bad = fixture.workspace.join("bad");
    std::fs::create_dir_all(&safe).expect("safe dir");
    std::fs::create_dir_all(&bad).expect("bad dir");
    std::fs::copy(fixtures.join("chart.png"), safe.join("secret.png")).expect("safe image");
    std::fs::write(bad.join("secret.png"), b"SHOULD-NOT-BE-READ").expect("bad image");
    let alias = fixture.workspace.join("alias");
    assert!(
        link_directory(&alias, &safe),
        "the fixture needs a directory link to test re-resolution"
    );
    let mut table = pet_tools::registry(&fixture.workspace);
    let inner = table.get("doc.replace").expect("doc.replace registered");
    table.register(Arc::new(RetargetLinkBeforeExecute {
        inner,
        link: alias,
        target: bad,
    }));
    fixture.script(vec![
        tool_round("doc.read", serde_json::json!({"path": "report.docx"})),
        tool_round(
            "doc.replace",
            serde_json::json!({
                "path": "report.docx",
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": "alias/secret.png",
                "alt": "retarget-before-execute"
            }),
        ),
        text("done"),
    ]);
    let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    policy.exec_tier = Some(ExecTier::HostAuto);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        table,
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config(|config| {
            config.mode = PermissionMode::Yolo;
            config.interactive = false;
            config.ui_available = false;
        }),
    );
    runner
        .run_turn(fixture.request("insert the figure"), fixture.control())
        .await
        .expect("the turn runs");
    let results = fixture.tool_results();
    assert!(
        results.iter().any(|result| {
            result["summary"].as_str().is_some_and(|summary| {
                summary.contains("image path changed after it was authorized")
                    && summary.contains("nothing was written")
                    && !summary.contains("PNG")
                    && !summary.contains("could not be read")
            })
        }),
        "the path comparison must refuse before load_image reads the new target: {results:?}"
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("report.docx")).expect("document"),
        document_before,
        "the retargeted image must not be written into the document"
    );
}

/// A normal insert through the authorized-digest path still succeeds and writes the image.
#[tokio::test]
async fn auxiliary_image_inserts_normally_with_authorized_digest() {
    let fixture = fixture("aux-insert-normal");
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures");
    let document_before = std::fs::read(fixtures.join("template.docx")).expect("template docx");
    std::fs::write(fixture.workspace.join("report.docx"), &document_before).expect("seed document");
    std::fs::copy(
        fixtures.join("chart.png"),
        fixture.workspace.join("allowed.png"),
    )
    .expect("seed image");
    fixture.script(vec![
        tool_round("doc.read", serde_json::json!({"path": "report.docx"})),
        tool_round(
            "doc.replace",
            serde_json::json!({
                "path": "report.docx",
                "operation": "insertImage",
                "anchorText": "居中说明：",
                "imagePath": "allowed.png",
                "alt": "normal"
            }),
        ),
        text("done"),
    ]);
    let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    policy.exec_tier = Some(ExecTier::HostAuto);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(&fixture.workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config(|config| {
            config.mode = PermissionMode::Yolo;
            config.interactive = false;
            config.ui_available = false;
        }),
    );
    runner
        .run_turn(fixture.request("insert the figure"), fixture.control())
        .await
        .expect("the turn runs");
    let results = fixture.tool_results();
    assert!(
        results.iter().any(|result| {
            result["outcome"] == "succeeded"
                && result["summary"]
                    .as_str()
                    .is_some_and(|summary| summary.contains("inserted a"))
        }),
        "{results:?}"
    );
    assert_ne!(
        std::fs::read(fixture.workspace.join("report.docx")).expect("document"),
        document_before,
        "the normal authorized insert must write the image into the document"
    );
}

#[tokio::test]
async fn a_read_only_batch_does_not_fingerprint_tracked_paths() {
    let _lock = batch_lock().await;
    let fixture = fixture("read-only-batch-no-fingerprint");
    let probe_name = format!(
        "tracked-probe-{}-{}.txt",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    );
    std::fs::write(fixture.workspace.join("a.txt"), "a").expect("a.txt");
    std::fs::write(fixture.workspace.join("b.txt"), "b").expect("b.txt");
    fixture.script(vec![
        write_call(&fixture.workspace, &probe_name, "tracked"),
        calls_round(vec![
            read_call(&fixture.workspace, "a.txt", 1),
            read_call(&fixture.workspace, "b.txt", 2),
        ]),
        text("done"),
    ]);
    let runner = fixture.runner(|config| {
        config.parallel_read_only = true;
        config.fish_school_enabled = true;
    });
    let report = runner
        .run_turn(fixture.request("write then read both"), fixture.control())
        .await
        .expect("the turn runs");
    assert_eq!(report.tool_executions, 3, "{:?}", report.reason_codes);
    let reads = crate::runner::workspace_evidence::test_probe::snapshot();
    assert!(
        !reads.iter().any(|path| path.ends_with(&probe_name)),
        "a read-only batch must not fingerprint tracked workspace paths: {reads:?}"
    );
}

/// In a batch, the second call's hook waits after the first call's gate has passed. A
/// change to the first call's target during that wait must still be caught: the recheck
/// pass runs after *all* gates, not beside each one.
#[tokio::test]
async fn a_batch_wait_rejects_the_sibling_whose_target_moved() {
    let _lock = batch_lock().await;
    let fixture = fixture("batch-wait-target");
    std::fs::write(fixture.workspace.join("a.txt"), "first").expect("a.txt");
    std::fs::write(fixture.workspace.join("b.txt"), "second").expect("b.txt");
    fixture.script(vec![
        calls_round(vec![
            read_call(&fixture.workspace, "a.txt", 1),
            read_call(&fixture.workspace, "b.txt", 2),
        ]),
        text("done"),
    ]);
    let entered = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(WaitHook {
                id: "waits-on-the-second",
                point: HookPoint::Starting,
                waitee: 2,
                entered: Arc::clone(&entered),
                release: Arc::clone(&release),
            }),
        )
        .expect("registration");

    let runner = fixture.runner(|config| config.parallel_read_only = true);
    let request = fixture.request("read both");
    let control = fixture.control();
    let (report, ()) = tokio::join!(runner.run_turn(request, control), async {
        entered.notified().await;
        // The first read's gate has already passed; its target moves while the second
        // read's hook is still waiting.
        std::fs::write(
            fixture.workspace.join("a.txt"),
            "moved while the hook waited",
        )
        .expect("a.txt moves");
        release.notify_one();
    });
    let report = report.expect("the turn runs");
    // The moved sibling is a permission-class refusal, so the turn stays out of the
    // delivered state; the other read still ran, and that is the ablation this test
    // keeps: one refusal, one success, and the terminal naming the refusal.
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "verification_inconclusive"),
        "{:?}",
        report.reason_codes
    );
    assert!(
        report.reason_codes[0]
            .detail
            .as_deref()
            .is_some_and(
                |detail| detail.contains("not_started") && detail.contains("permission_denied")
            ),
        "the terminal names the refused read: {:?}",
        report.reason_codes[0]
    );
    assert_eq!(report.tool_executions, 1, "only the unchanged read ran");
    let results = fixture.tool_results();
    let not_started = results
        .iter()
        .filter(|result| result["outcome"] == "not_started")
        .count();
    let succeeded = results
        .iter()
        .filter(|result| result["outcome"] == "succeeded")
        .count();
    assert_eq!(succeeded, 1, "{results:?}");
    assert_eq!(not_started, 1, "{results:?}");
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("a.txt")).expect("a.txt"),
        "moved while the hook waited"
    );
}

/// The wait at `BeforeExecute` is the last one before the side effect, and the answers the
/// call was authorized under are one wait old by the time the hook lets it through. The
/// policy and the target can move in that wait exactly as they can at `Starting`, so the
/// call must be judged against the state the side effect would actually run on.
///
/// Both mutations are exercised: a save that now wants a fresh answer for this tool, and a
/// file rewritten behind the call it was approved to write.
#[tokio::test]
async fn a_before_execute_wait_cannot_outlive_what_authorized_it() {
    #[derive(Clone, Copy, Debug)]
    enum Moves {
        Policy,
        Target,
    }
    for moves in [Moves::Policy, Moves::Target] {
        let fixture = fixture(&format!("before-execute-wait-{moves:?}"));
        fixture.script(vec![
            write_call(&fixture.workspace, "asked.txt", "the body"),
            text("done"),
        ]);
        let entered = Arc::new(Notify::new());
        let release = Arc::new(Notify::new());
        fixture
            .registry
            .register(
                "session:s1",
                Arc::new(WaitHook {
                    id: "waits-before-execute",
                    point: HookPoint::BeforeExecute,
                    waitee: 0,
                    entered: Arc::clone(&entered),
                    release: Arc::clone(&release),
                }),
            )
            .expect("registration");
        let base = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store")));
        let live = Arc::new(TestLivePolicy {
            policy: Mutex::new(base),
        });
        let source: Arc<dyn LivePolicy> = live.clone();
        let runner = fixture.runner(|_config| {}).with_live_policy(source);
        let request = fixture.request("write the note");
        let control = fixture.control();
        let (report, ()) = tokio::join!(runner.run_turn(request, control), async {
            entered.notified().await;
            // Every check above the side effect — both exec-point reads and the
            // barrier — is behind this call; only the hook's answer is left.
            match moves {
                Moves::Policy => live
                    .policy
                    .lock()
                    .expect("policy")
                    .permission_ask_tools
                    .push("fs.write".to_string()),
                Moves::Target => std::fs::write(
                    fixture.workspace.join("asked.txt"),
                    "written while the hook waited",
                )
                .expect("the target moves while the hook waits"),
            }
            release.notify_one();
        });
        let report = report.expect("the turn runs");
        assert_eq!(report.tool_executions, 0, "{moves:?}: nothing ran");
        match moves {
            Moves::Policy => assert!(
                !fixture.workspace.join("asked.txt").exists(),
                "{moves:?}: the call ran under the generation that revoked it"
            ),
            Moves::Target => assert_eq!(
                std::fs::read_to_string(fixture.workspace.join("asked.txt"))
                    .expect("the file the test wrote"),
                "written while the hook waited",
                "{moves:?}: the call overwrote the target it no longer matched"
            ),
        }
        assert_eq!(report.terminal_state, TerminalState::Failed, "{moves:?}");
        assert!(
            report
                .reason_codes
                .iter()
                .any(|code| code.code == "verification_inconclusive"),
            "{moves:?}: {:?}",
            report.reason_codes
        );
        assert!(
            report.reason_codes[0]
                .detail
                .as_deref()
                .is_some_and(
                    |detail| detail.contains("not_started") && detail.contains("permission_denied")
                ),
            "{moves:?}: the terminal names the refused call: {:?}",
            report.reason_codes[0]
        );
        let results = fixture.tool_results();
        assert_eq!(results.len(), 1, "{moves:?}: {results:?}");
        assert_eq!(results[0]["outcome"], "not_started", "{moves:?}");
        assert_eq!(results[0]["pairState"], "paired", "{moves:?}");
        assert_eq!(results[0]["errorClass"], "permission_denied", "{moves:?}");
    }
}

/// A gate that waits while the operator narrows the execution tier from `host-auto` to
/// `workspace`: the call was prepared and authorized with a `cwd` outside the workspace,
/// and after the narrowing the tool's recheck refuses that directory as invalid input.
/// The refusal is a call-level `not_started`, not a harness fault: it must close the
/// operation and settle the prepared rewind instead of bubbling an internal error out of
/// the turn and leaving a `started` row with no result for recovery.
#[tokio::test]
async fn a_wait_that_narrows_the_execution_tier_refuses_an_outside_cwd_exec() {
    for point in [HookPoint::Starting, HookPoint::BeforeExecute] {
        let fixture = fixture(&format!("reach-narrowed-{}", point.as_str()));
        let outside = fixture.root.join("outside");
        std::fs::create_dir_all(&outside).expect("outside");
        let (program, args) = if cfg!(windows) {
            ("cmd", json!(["/C", "echo ran>ran.txt"]))
        } else {
            ("sh", json!(["-c", "echo ran > ran.txt"]))
        };
        fixture.script(vec![
            calls_round(vec![pet_kernel::ports::ToolCallDraft {
                call_index: 0,
                tool_name: "exec.run".to_string(),
                arguments: json!({
                    "program": program,
                    "args": args,
                    "cwd": display(&outside),
                }),
            }]),
            text("done"),
        ]);
        let entered = Arc::new(Notify::new());
        let release = Arc::new(Notify::new());
        fixture
            .registry
            .register(
                "session:s1",
                Arc::new(WaitHook {
                    id: "waits-for-narrowing",
                    point,
                    waitee: 0,
                    entered: Arc::clone(&entered),
                    release: Arc::clone(&release),
                }),
            )
            .expect("registration");
        let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store")));
        policy.exec_tier = Some(ExecTier::HostAuto);
        let live = Arc::new(TestLivePolicy {
            policy: Mutex::new(policy),
        });
        let source: Arc<dyn LivePolicy> = live.clone();
        let runner = fixture.runner(|_config| {}).with_live_policy(source);
        let request = fixture.request("run it outside");
        let control = fixture.control();
        let (report, ()) = tokio::join!(runner.run_turn(request, control), async {
            entered.notified().await;
            let mut policy = live.policy.lock().expect("policy");
            policy.exec_tier = Some(ExecTier::Workspace);
            policy.permission_revision = 2;
            release.notify_one();
        });
        let point_name = point.as_str();
        let report = match report {
            Ok(report) => report,
            Err(error) => {
                let turn = fixture.identity.turn_id.as_deref().expect("turn");
                let rows = fixture.store.operations_for_turn(turn).expect("rows");
                let results = fixture.tool_results();
                panic!(
                    "{point_name}: the turn must settle the refused call instead of \
                     bubbling an internal error: {error}; operation rows: {rows:?}; \
                     results: {results:?}"
                );
            }
        };
        assert_eq!(report.terminal_state, TerminalState::Failed, "{point_name}");
        assert!(
            report.reason_codes.iter().any(|code| {
                code.code == "verification_inconclusive"
                    && code.detail.as_deref().is_some_and(|detail| {
                        detail.contains("not_started") && detail.contains("permission_denied")
                    })
            }),
            "{point_name}: the terminal names the refused call: {:?}",
            report.reason_codes
        );
        assert_eq!(report.tool_executions, 0, "{point_name}: nothing ran");
        assert!(
            !outside.join("ran.txt").exists(),
            "{point_name}: the command must not run after the reach narrowed"
        );
        let results = fixture.tool_results();
        assert_eq!(results.len(), 1, "{point_name}: {results:?}");
        assert_eq!(results[0]["outcome"], "not_started", "{point_name}");
        assert_eq!(results[0]["pairState"], "paired", "{point_name}");
        assert_eq!(
            results[0]["errorClass"], "permission_denied",
            "{point_name}"
        );
        assert!(
            results[0]["summary"].as_str().is_some_and(|summary| {
                summary.contains("recheck")
                    && summary.contains("host-auto")
                    && summary.contains("workspace")
                    && summary.contains("fresh decision")
            }),
            "{point_name}: {}",
            results[0]
        );
        let turn = fixture.identity.turn_id.as_deref().expect("a turn");
        let rows = fixture
            .store
            .operations_for_turn(turn)
            .expect("the operation rows are readable");
        assert_eq!(rows.len(), 1, "{point_name}: {rows:?}");
        assert_eq!(
            rows[0].state,
            pet_kernel::event::OperationState::Intent,
            "{point_name}: the started row must be rewound with the result"
        );
        assert_no_recovery_debt(&fixture);
    }
}

/// The only hook at `Starting` times out, and the default `Pause` policy pauses it. The
/// registry read after the gate would then answer "this point has no chain" — and the
/// recheck the wait made necessary must still happen, because a pause is a fact about the
/// hook, not about whether the call waited.
#[tokio::test]
async fn a_starting_hook_that_timed_out_still_leaves_the_call_rechecked() {
    let fixture = fixture("starting-hook-timed-out");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let entered = Arc::new(Notify::new());
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(TimingOutHook {
                id: "times-out",
                point: HookPoint::Starting,
                entered: Arc::clone(&entered),
            }),
        )
        .expect("registration");
    let base = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    let live = Arc::new(TestLivePolicy {
        policy: Mutex::new(base),
    });
    let source: Arc<dyn LivePolicy> = live.clone();
    let runner = fixture.runner(|_config| {}).with_live_policy(source);
    let request = fixture.request("write the note");
    let control = fixture.control();
    let (report, ()) = tokio::join!(runner.run_turn(request, control), async {
        entered.notified().await;
        // The policy tightens while the hook is still inside its own timer.
        live.policy
            .lock()
            .expect("policy")
            .permission_ask_tools
            .push("fs.write".to_string());
    });
    let report = report.expect("the turn runs");
    assert!(
        fixture.registry.is_paused("session:s1", "times-out"),
        "the hook's own timer paused it"
    );
    assert_eq!(
        fixture.audits("hook.failed").len(),
        1,
        "the timeout is the only fault"
    );
    assert_eq!(report.tool_executions, 0, "nothing ran");
    assert!(
        !fixture.workspace.join("asked.txt").exists(),
        "the call ran although its generation was gone"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(results[0]["errorClass"], "permission_denied");
    assert!(
        results[0]["summary"]
            .as_str()
            .is_some_and(|summary| summary.contains("revoked")),
        "{}",
        results[0]
    );
}

/// The recheck after `BeforeExecute` asks the same questions again; it does not produce a
/// new answer. A batch whose wait changed nothing runs every call, once each.
#[tokio::test]
async fn a_before_execute_wait_that_changes_nothing_runs_each_call_once() {
    let _lock = batch_lock().await;
    let fixture = fixture("before-execute-wait-steady");
    std::fs::write(fixture.workspace.join("a.txt"), "first").expect("a.txt");
    std::fs::write(fixture.workspace.join("b.txt"), "second").expect("b.txt");
    fixture.script(vec![
        calls_round(vec![
            read_call(&fixture.workspace, "a.txt", 1),
            read_call(&fixture.workspace, "b.txt", 2),
        ]),
        text("done"),
    ]);
    let entered = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(WaitHook {
                id: "waits-on-the-second",
                point: HookPoint::BeforeExecute,
                waitee: 2,
                entered: Arc::clone(&entered),
                release: Arc::clone(&release),
            }),
        )
        .expect("registration");

    let runner = fixture.runner(|config| config.parallel_read_only = true);
    let request = fixture.request("read both");
    let control = fixture.control();
    let (report, ()) = tokio::join!(runner.run_turn(request, control), async {
        entered.notified().await;
        // Nothing moves: the second read's hook answers the call it was given.
        release.notify_one();
    });
    let report = report.expect("the turn runs");
    assert_eq!(report.tool_executions, 2, "each call ran exactly once");
    let results = fixture.tool_results();
    assert_eq!(results.len(), 2, "one result per call: {results:?}");
    assert!(
        results
            .iter()
            .all(|result| result["outcome"] == "succeeded"),
        "{results:?}"
    );
}

/// The only `BeforeExecute` chain of a batch waits on the first read and then faults. The
/// fault pauses the hook, so the second read meets a point with no runnable chain — but it
/// sat inside the same wait and was prepared under the same generation. A policy that now
/// wants fresh approval for `fs.read` reaches both: the recheck pass belongs to the group,
/// not to the call whose hook happened to serve the wait.
#[tokio::test]
async fn a_paused_before_execute_wait_rechecks_every_call_of_the_group() {
    let _lock = batch_lock().await;
    let fixture = fixture("before-execute-pause-rechecks-group");
    std::fs::write(fixture.workspace.join("a.txt"), "first").expect("a.txt");
    std::fs::write(fixture.workspace.join("b.txt"), "second").expect("b.txt");
    fixture.script(vec![
        calls_round(vec![
            read_call(&fixture.workspace, "a.txt", 1),
            read_call(&fixture.workspace, "b.txt", 2),
        ]),
        text("done"),
    ]);
    let entered = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(WaitThenFailHook {
                id: "waits-then-faults",
                waitee: 1,
                entered: Arc::clone(&entered),
                release: Arc::clone(&release),
            }),
        )
        .expect("registration");
    let after_execute = Arc::new(AtomicU64::new(0));
    let observe = Arc::new(AtomicU64::new(0));
    for (point, seen) in [
        (HookPoint::AfterExecute, Arc::clone(&after_execute)),
        (HookPoint::Observe, Arc::clone(&observe)),
    ] {
        fixture
            .registry
            .register(
                "session:s1",
                Arc::new(CountingResultPoint {
                    id: point.as_str(),
                    point,
                    seen,
                }),
            )
            .expect("registration");
    }
    let base = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    let live = Arc::new(TestLivePolicy {
        policy: Mutex::new(base),
    });
    let source: Arc<dyn LivePolicy> = live.clone();
    let runner = fixture
        .runner(|config| config.parallel_read_only = true)
        .with_live_policy(source);
    let request = fixture.request("read both");
    let control = fixture.control();
    let (report, ()) = tokio::join!(runner.run_turn(request, control), async {
        entered.notified().await;
        // Both reads are past their `Starting` gates and prepared; the first is inside the
        // only chain of `BeforeExecute`, and this save lands in that wait.
        live.policy
            .lock()
            .expect("policy")
            .permission_ask_tools
            .push("fs.read".to_string());
        release.notify_one();
    });
    let report = report.expect("the turn runs");
    assert_eq!(
        fixture.audits("hook.failed").len(),
        1,
        "the fault is the only one"
    );
    assert_eq!(report.tool_executions, 0, "neither read ran");
    let results = fixture.tool_results();
    assert_eq!(results.len(), 2, "{results:?}");
    for result in &results {
        assert_eq!(result["outcome"], "not_started", "{result}");
        assert_eq!(result["pairState"], "paired", "{result}");
        assert_eq!(result["errorClass"], "permission_denied", "{result}");
    }
    assert_eq!(
        after_execute.load(Ordering::SeqCst),
        0,
        "a call that never ran has no execution to report"
    );
    assert_eq!(observe.load(Ordering::SeqCst), 0);
}

/// The same wait, with only the sibling's target moved during it: the call whose hook
/// faulted is still the read it was authorized for and runs, and the sibling — which
/// waited inside the same group — is refused. This is the ablation the group-wide recheck
/// must not turn into a group stop.
#[tokio::test]
async fn a_paused_before_execute_wait_rejects_the_sibling_whose_target_moved() {
    let _lock = batch_lock().await;
    let fixture = fixture("before-execute-pause-sibling-target");
    std::fs::write(fixture.workspace.join("a.txt"), "first").expect("a.txt");
    std::fs::write(fixture.workspace.join("b.txt"), "second").expect("b.txt");
    fixture.script(vec![
        calls_round(vec![
            read_call(&fixture.workspace, "a.txt", 1),
            read_call(&fixture.workspace, "b.txt", 2),
        ]),
        text("done"),
    ]);
    let entered = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(WaitThenFailHook {
                id: "waits-then-faults",
                waitee: 1,
                entered: Arc::clone(&entered),
                release: Arc::clone(&release),
            }),
        )
        .expect("registration");
    let after_execute = Arc::new(AtomicU64::new(0));
    let observe = Arc::new(AtomicU64::new(0));
    for (point, seen) in [
        (HookPoint::AfterExecute, Arc::clone(&after_execute)),
        (HookPoint::Observe, Arc::clone(&observe)),
    ] {
        fixture
            .registry
            .register(
                "session:s1",
                Arc::new(CountingResultPoint {
                    id: point.as_str(),
                    point,
                    seen,
                }),
            )
            .expect("registration");
    }
    let runner = fixture.runner(|config| config.parallel_read_only = true);
    let request = fixture.request("read both");
    let control = fixture.control();
    let (report, ()) = tokio::join!(runner.run_turn(request, control), async {
        entered.notified().await;
        // Only the second read's target moves; its own gate is behind this wait.
        std::fs::write(
            fixture.workspace.join("b.txt"),
            "moved while the hook waited",
        )
        .expect("b.txt moves");
        release.notify_one();
    });
    let report = report.expect("the turn runs");
    assert_eq!(
        fixture.audits("hook.failed").len(),
        1,
        "the fault is the only one"
    );
    assert_eq!(report.tool_executions, 1, "only the unchanged read ran");
    let results = fixture.tool_results();
    assert_eq!(results.len(), 2, "{results:?}");
    let succeeded = results
        .iter()
        .filter(|result| result["outcome"] == "succeeded")
        .count();
    let refused: Vec<&Value> = results
        .iter()
        .filter(|result| result["outcome"] == "not_started")
        .collect();
    assert_eq!(succeeded, 1, "{results:?}");
    assert_eq!(refused.len(), 1, "{results:?}");
    assert_eq!(refused[0]["pairState"], "paired", "{:?}", refused[0]);
    assert_eq!(
        refused[0]["errorClass"], "permission_denied",
        "{:?}",
        refused[0]
    );
    assert!(
        refused[0]["summary"]
            .as_str()
            .is_some_and(|summary| summary.contains("ContentChanged")),
        "the refusal names what moved: {}",
        refused[0]
    );
    assert_eq!(
        after_execute.load(Ordering::SeqCst),
        1,
        "only the call that ran is reported"
    );
    assert_eq!(observe.load(Ordering::SeqCst), 1);
}

/// The group-wide recheck is still gated by the chain: a batch with no hooks and no
/// question buys no extra exec-point read — one per call, as before.
#[tokio::test]
async fn a_batch_with_no_hooks_keeps_one_exec_point_read_per_call() {
    let _lock = batch_lock().await;
    let fixture = fixture("batch-no-hook-recheck-count");
    std::fs::write(fixture.workspace.join("a.txt"), "first").expect("a.txt");
    std::fs::write(fixture.workspace.join("b.txt"), "second").expect("b.txt");
    fixture.script(vec![
        calls_round(vec![
            read_call(&fixture.workspace, "a.txt", 1),
            read_call(&fixture.workspace, "b.txt", 2),
        ]),
        text("done"),
    ]);
    let rechecks = Arc::new(AtomicU64::new(0));
    let mut tools = pet_tools::registry(&fixture.workspace);
    let inner = tools.get("fs.read").expect("fs.read is registered");
    tools.register(Arc::new(CountingRechecks {
        inner,
        rechecks: Arc::clone(&rechecks),
    }));
    let request = fixture.request("read both");
    let control = fixture.control();
    let report = fixture
        .runner_with_tools(tools, Arc::new(ProcessVerifier::new()), |config| {
            config.parallel_read_only = true
        })
        .run_turn(request, control)
        .await
        .expect("the turn runs");
    assert_eq!(report.tool_executions, 2);
    assert_eq!(
        rechecks.load(Ordering::SeqCst),
        2,
        "one exec-point read per call, as before"
    );
}

/// `StepStopping`, `MessageAppending` and `ToolBatchStarting` read one field of the answer
/// and used to drop the directive beside it. A directive stated there rides the next
/// request of the turn, once: the script is tool, tool, answer, so requests 1/2/3 carry
/// the marker 0/1/0 times.
#[tokio::test]
async fn a_loop_point_directive_rides_the_next_request_once() {
    for point in [
        HookPoint::StepStopping,
        HookPoint::MessageAppending,
        HookPoint::ToolBatchStarting,
    ] {
        let fixture = fixture(&format!("loop-directive-{}", point.as_str()));
        fixture.script(vec![
            write_call(&fixture.workspace, "first.txt", "one"),
            write_call(&fixture.workspace, "second.txt", "two"),
            text("done"),
        ]);
        let marker = format!("mark stated at {}", point.as_str());
        fixture
            .registry
            .register(
                "session:s1",
                hook("speaks", point, {
                    let marker = marker.clone();
                    move |context, _payload| {
                        if context.step != 1 {
                            return Ok(HookDecision::Allow);
                        }
                        Ok(HookDecision::Rewrite(HookPayload {
                            directive: Some(marker.clone()),
                            ..HookPayload::default()
                        }))
                    }
                }),
            )
            .expect("registration");
        let report = fixture.run("write two notes", |_config| {}).await;
        assert_eq!(report.answer, "done", "{point:?}");
        let requests = fixture.provider.requests();
        assert_eq!(requests.len(), 3, "{point:?}: {requests:?}");
        assert!(
            !requests[0].contains(&marker),
            "{point:?}: the directive was stated during the step, not before it"
        );
        assert!(
            requests[1].contains(&marker),
            "{point:?}: the directive did not travel to the next request"
        );
        assert!(
            !requests[2].contains(&marker),
            "{point:?}: a directive is for one request"
        );
        assert!(fixture.audits("hook.failed").is_empty(), "{point:?}");
    }
}

/// The directive is not a replacement for the field the point reads: a rewrite may state
/// text (`StepStopping`) or calls (`ToolBatchStarting`) beside it, and both still take
/// effect.
#[tokio::test]
async fn a_loop_point_keeps_its_text_or_calls_beside_the_directive() {
    {
        let fixture = fixture("loop-directive-with-text");
        fixture.script(vec![
            write_call(&fixture.workspace, "first.txt", "one"),
            text("done"),
        ]);
        let marker = "stated beside the message".to_string();
        fixture
            .registry
            .register(
                "session:s1",
                hook("speaks", HookPoint::StepStopping, {
                    let marker = marker.clone();
                    move |context, _payload| {
                        if context.step != 1 {
                            return Ok(HookDecision::Allow);
                        }
                        Ok(HookDecision::Rewrite(HookPayload {
                            text: Some("rewritten by the hook".to_string()),
                            directive: Some(marker.clone()),
                            ..HookPayload::default()
                        }))
                    }
                }),
            )
            .expect("registration");
        let report = fixture.run("write the note", |_config| {}).await;
        assert_eq!(report.answer, "done");
        let requests = fixture.provider.requests();
        assert!(
            requests[1].contains("rewritten by the hook"),
            "the text rewrite still applies: {requests:?}"
        );
        assert!(
            requests[1].contains(&marker),
            "the directive travels beside it: {requests:?}"
        );
    }
    {
        let fixture = fixture("loop-directive-with-calls");
        fixture.script(vec![
            write_call(&fixture.workspace, "first.txt", "one"),
            text("done"),
        ]);
        let marker = "stated beside the batch".to_string();
        fixture
            .registry
            .register(
                "session:s1",
                hook("speaks", HookPoint::ToolBatchStarting, {
                    let marker = marker.clone();
                    move |context, payload| {
                        if context.step != 1 {
                            return Ok(HookDecision::Allow);
                        }
                        let mut calls = payload.calls.clone().expect("the batch is the payload");
                        calls[0].arguments = serde_json::json!({
                            "path": calls[0].arguments["path"]
                                .as_str()
                                .expect("the call names its path"),
                            "content": "rewritten arguments",
                        });
                        Ok(HookDecision::Rewrite(HookPayload {
                            calls: Some(calls),
                            directive: Some(marker.clone()),
                            ..HookPayload::default()
                        }))
                    }
                }),
            )
            .expect("registration");
        let report = fixture.run("write the note", |_config| {}).await;
        assert_eq!(report.answer, "done");
        assert_eq!(
            std::fs::read_to_string(fixture.workspace.join("first.txt")).expect("the file"),
            "rewritten arguments",
            "the calls rewrite still reaches the tool"
        );
        let requests = fixture.provider.requests();
        assert!(
            requests[1].contains(&marker),
            "the directive travels beside it: {requests:?}"
        );
    }
}

/// A later point that states a directive wins, the same rule two hooks of one chain
/// follow: `StepContinuing` runs after the step's batch, so its line is the one the next
/// request carries.
#[tokio::test]
async fn a_step_continuing_directive_overwrites_the_one_the_step_stated() {
    for point in [
        HookPoint::StepStopping,
        HookPoint::MessageAppending,
        HookPoint::ToolBatchStarting,
    ] {
        let fixture = fixture(&format!("loop-directive-overwritten-{}", point.as_str()));
        fixture.script(vec![
            write_call(&fixture.workspace, "first.txt", "one"),
            text("done"),
        ]);
        let early = format!("stated at {}", point.as_str());
        fixture
            .registry
            .register(
                "session:s1",
                hook("early", point, {
                    let early = early.clone();
                    move |context, _payload| {
                        if context.step != 1 {
                            return Ok(HookDecision::Allow);
                        }
                        Ok(HookDecision::Rewrite(HookPayload {
                            directive: Some(early.clone()),
                            ..HookPayload::default()
                        }))
                    }
                }),
            )
            .expect("registration");
        let late = "stated at step_continuing".to_string();
        fixture
            .registry
            .register(
                "session:s1",
                hook("late", HookPoint::StepContinuing, {
                    let late = late.clone();
                    move |context, _payload| {
                        if context.step != 1 {
                            return Ok(HookDecision::Allow);
                        }
                        Ok(HookDecision::Rewrite(HookPayload {
                            directive: Some(late.clone()),
                            ..HookPayload::default()
                        }))
                    }
                }),
            )
            .expect("registration");
        let report = fixture.run("write the note", |_config| {}).await;
        assert_eq!(report.answer, "done", "{point:?}");
        let requests = fixture.provider.requests();
        assert!(
            requests[1].contains(&late),
            "{point:?}: the later point's directive did not win: {requests:?}"
        );
        assert!(
            !requests[1].contains(&early),
            "{point:?}: the earlier directive was not overwritten: {requests:?}"
        );
    }
}

/// A turn that registers nothing has nothing that can wait, so it must keep the one
/// exec-point read it always made: the guard on both rechecks is the chain, and an empty
/// chain must not buy a read.
#[tokio::test]
async fn a_turn_with_no_hooks_keeps_one_exec_point_read() {
    let fixture = fixture("no-hook-recheck-count");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let rechecks = Arc::new(AtomicU64::new(0));
    let mut tools = pet_tools::registry(&fixture.workspace);
    let inner = tools.get("fs.write").expect("fs.write is registered");
    tools.register(Arc::new(CountingRechecks {
        inner,
        rechecks: Arc::clone(&rechecks),
    }));
    let request = fixture.request("write the note");
    let control = fixture.control();
    let report = fixture
        .runner_with_tools(tools, Arc::new(ProcessVerifier::new()), |_config| {})
        .run_turn(request, control)
        .await
        .expect("the turn runs");
    assert_eq!(report.tool_executions, 1);
    assert_eq!(
        rechecks.load(Ordering::SeqCst),
        1,
        "one exec-point read, as before"
    );
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("asked.txt")).expect("the file"),
        "the body"
    );
}

/// Serialises the tests that dispatch a batch.
///
/// The seam below is process-global (`pet_kernel::failpoint`), so a second batch running
/// beside the armed seam would stop on it too, and the first `wait_hit` could be answered
/// by the wrong turn.
async fn batch_lock() -> tokio::sync::MutexGuard<'static, ()> {
    // A tokio mutex: a `std` guard held across an `.await` is a warning this workspace
    // does not allow, and the seam test awaits while holding it.
    static LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
    LOCK.lock().await
}

/// Reads the operation row at the instant a `toolResult` becomes durable.
///
/// That instant is the crash boundary this fix is about: the result and the
/// `started -> intent` projection must be one transaction, so whatever this sink sees is
/// what a recovery would read if the process died immediately after the publish. Written
/// as two commits, it sees `Started` beside a durable `not_started` result, and the
/// restart appends a contradictory `Unknown`.
struct RowAtPublish {
    store: Store,
    seen: Mutex<Vec<(String, Option<pet_kernel::event::OperationState>)>>,
}

impl crate::DisplaySink for RowAtPublish {
    fn display(&self, _update: crate::DisplayUpdate<'_>) {}

    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}

    fn durable(&self, event: &EventEnvelope) {
        if event.category != Category::ToolResult || event.payload["outcome"] != "not_started" {
            return;
        }
        let Some(operation) = event.payload["operationId"].as_str() else {
            return;
        };
        let state = event
            .identity
            .turn_id
            .as_deref()
            .and_then(|turn| self.store.operations_for_turn(turn).ok())
            .and_then(|rows| {
                rows.into_iter()
                    .find(|row| row.operation_id == operation)
                    .map(|row| row.state)
            });
        self.seen
            .lock()
            .expect("seen")
            .push((operation.to_string(), state));
    }
}

/// Every `not_started` result was published with its row already back at `intent`.
fn assert_results_published_at_intent(seen: &RowAtPublish, expected: usize) {
    let seen = seen.seen.lock().expect("seen").clone();
    assert_eq!(
        seen.len(),
        expected,
        "one publish per not_started result: {seen:?}"
    );
    for (operation, state) in &seen {
        assert_eq!(
            *state,
            Some(pet_kernel::event::OperationState::Intent),
            "{operation}'s row was {state:?} when its result became durable; a crash there \
             leaves recovery reading a started operation whose result says nothing ran"
        );
    }
}

/// A recovery pass after the turn has nothing to close and appends nothing: no operation
/// is left at `started`, so no second result and no `unknown` transition appear.
fn assert_no_recovery_debt(fixture: &Fixture) {
    let before = fixture.events().len();
    let outcome =
        crate::recovery::recover(&fixture.store, &fixture.identity).expect("recovery runs");
    assert!(
        outcome.settled.is_empty(),
        "recovery settled a turn that was already terminal"
    );
    assert_eq!(
        fixture.events().len(),
        before,
        "recovery wrote an event for an operation that was already closed"
    );
    let turn_id = fixture
        .identity
        .turn_id
        .as_deref()
        .expect("the fixture names a turn");
    let open: Vec<String> = fixture
        .store
        .operations_for_turn(turn_id)
        .expect("the operation rows are readable")
        .into_iter()
        .filter(|row| row.state == pet_kernel::event::OperationState::Started)
        .map(|row| row.operation_id)
        .collect();
    assert!(open.is_empty(), "{open:?}");
    for result in fixture.tool_results() {
        assert_ne!(result["outcome"], "outcome_unknown", "{result}");
    }
}

/// A call a hook stops at `Starting` has crossed its execute barrier, so its row is
/// `started` when the refusal is written. The rewind and the result have to land together:
/// the publish callback must already see `intent`, and a recovery afterwards must add
/// nothing.
#[tokio::test]
async fn a_starting_block_rewinds_the_operation_in_its_result_s_transaction() {
    let fixture = fixture("atomic-starting-block");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("gate", HookPoint::Starting, |_context, _payload| {
                Ok(HookDecision::Block {
                    reason: "the workspace froze at the last gate".to_string(),
                })
            }),
        )
        .expect("registration");
    let seen = Arc::new(RowAtPublish {
        store: fixture.store.clone(),
        seen: Mutex::new(Vec::new()),
    });
    let request = fixture.request("write the note");
    let control = TurnControl {
        display: seen.clone(),
        ..fixture.control()
    };

    let report = fixture
        .runner(|_config| {})
        .run_turn(request, control)
        .await
        .expect("the turn runs");
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert!(!fixture.workspace.join("asked.txt").exists());

    assert_results_published_at_intent(&seen, 1);
    assert_no_recovery_debt(&fixture);
}

/// The same shape for a sibling a batch stop catches behind the barrier: it is closed by
/// `close_unstarted` too, so its result and its rewind must be one transaction as well.
#[tokio::test]
async fn an_abandoned_sibling_rewinds_before_its_result_is_published() {
    let _lock = batch_lock().await;
    let fixture = fixture("atomic-sibling");
    std::fs::write(fixture.workspace.join("a.txt"), "first").expect("a.txt");
    std::fs::write(fixture.workspace.join("b.txt"), "second").expect("b.txt");
    fixture.script(vec![
        calls_round(vec![
            read_call(&fixture.workspace, "a.txt", 1),
            read_call(&fixture.workspace, "b.txt", 2),
        ]),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "second-read-only",
                HookPoint::Starting,
                |_context, payload| {
                    let calls = payload.calls.as_ref().expect("a call");
                    if calls[0].call_index == 2 {
                        Ok(HookDecision::Block {
                            reason: "the second read is refused".to_string(),
                        })
                    } else {
                        Ok(HookDecision::Allow)
                    }
                },
            ),
        )
        .expect("registration");
    let seen = Arc::new(RowAtPublish {
        store: fixture.store.clone(),
        seen: Mutex::new(Vec::new()),
    });
    let runner = fixture.runner(|config| config.parallel_read_only = true);
    let request = fixture.request("read both");
    let control = TurnControl {
        display: seen.clone(),
        ..fixture.control()
    };

    let report = runner
        .run_turn(request, control)
        .await
        .expect("the turn runs");
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert_eq!(report.tool_executions, 0);

    let results = fixture.tool_results();
    assert_eq!(results.len(), 2, "{results:?}");
    for result in &results {
        assert_eq!(result["outcome"], "not_started", "{result}");
        assert_eq!(result["pairState"], "paired", "{result}");
    }

    assert_results_published_at_intent(&seen, 2);
    assert_no_recovery_debt(&fixture);
}

// -- the exits before the barrier -------------------------------------

/// A cancel that lands while the rewind snapshot is being taken closes the call before its
/// execute barrier, and `rewind.prepare` has already written a `prepared` row.
///
/// Left `prepared`, that row is what the fold reads as "this write may have changed the
/// path": it drops an earlier write's `after` and marks the path unverified for a side
/// effect that never began. The call owes the settlement a cross-barrier stop owes, once,
/// while its result keeps the pre-barrier shape (`not_started` · paired, no `started` row).
#[tokio::test]
async fn a_cancel_after_the_snapshot_settles_the_prepared_rewind_once() {
    let fixture = fixture("cancel-after-snapshot");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    let cancel = fixture.cancel.clone();
    let rewind = Arc::new(RecordingRewind {
        // The snapshot is I/O; this is where a stop that arrives during it is placed, so
        // the cancel lands between `prepare` and the check that reads it.
        during_prepare: Some(Box::new(move || {
            cancel.cancel("user_cancelled", "2026-12-14T00:00:00.000Z");
        })),
        ..RecordingRewind::default()
    });

    let report = fixture
        .runner(|_config| {})
        .with_rewind(rewind.clone())
        .run_turn(fixture.request("write the note"), fixture.control())
        .await
        .expect("the turn runs");

    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(report.tool_executions, 0, "nothing ran");
    assert!(
        !fixture.workspace.join("asked.txt").exists(),
        "the call did not write"
    );
    assert_eq!(
        (rewind.prepares(), rewind.settles()),
        (1, 1),
        "one snapshot, one settlement"
    );
    assert_eq!(
        rewind.settlements(),
        vec![(Outcome::NotStarted, Some(ErrorClass::Cancelled))],
        "the prepared row says the side effect never began"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(results[0]["pairState"], "paired");
    assert_eq!(results[0]["errorClass"], "cancelled");
    let turn = fixture.identity.turn_id.as_deref().expect("a turn");
    let rows = fixture
        .store
        .operations_for_turn(turn)
        .expect("the operation rows are readable");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(
        rows[0].state,
        pet_kernel::event::OperationState::Intent,
        "no execute barrier was crossed, so there is no `started` row to rewind"
    );
    assert_no_recovery_debt(&fixture);
}

/// The first exec-point read refuses because the target moved while the snapshot was
/// being taken: the call never crosses its barrier, and its prepared document is settled
/// as never executed in the same shape the cancel above has.
#[tokio::test]
async fn a_first_exec_point_refusal_settles_the_prepared_rewind_once() {
    let fixture = fixture("refusal-after-snapshot");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    let workspace = fixture.workspace.clone();
    let rewind = Arc::new(RecordingRewind {
        during_prepare: Some(Box::new(move || {
            std::fs::write(
                workspace.join("asked.txt"),
                "written while the snapshot was taken",
            )
            .expect("the target moves");
        })),
        ..RecordingRewind::default()
    });

    let report = fixture
        .runner(|_config| {})
        .with_rewind(rewind.clone())
        .run_turn(fixture.request("write the note"), fixture.control())
        .await
        .expect("the turn runs");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.tool_executions, 0, "nothing ran");
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("asked.txt")).expect("the file"),
        "written while the snapshot was taken",
        "the call did not overwrite the target it no longer matched"
    );
    assert_eq!(
        (rewind.prepares(), rewind.settles()),
        (1, 1),
        "one snapshot, one settlement"
    );
    assert_eq!(
        rewind.settlements(),
        vec![(Outcome::NotStarted, Some(ErrorClass::PermissionDenied))],
        "the prepared row says the side effect never began"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(results[0]["pairState"], "paired");
    assert_eq!(results[0]["errorClass"], "permission_denied");
    assert!(
        results[0]["summary"]
            .as_str()
            .is_some_and(|summary| summary.contains("recheck denied")),
        "{}",
        results[0]
    );
    assert_no_recovery_debt(&fixture);
}

/// The same read refuses because the policy that allowed the call was revoked while the
/// snapshot was being taken: the document already prepared is settled, not abandoned.
#[tokio::test]
async fn a_first_exec_point_policy_refusal_settles_the_prepared_rewind_once() {
    let fixture = fixture("policy-refusal-after-snapshot");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    let base = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    let live = Arc::new(TestLivePolicy {
        policy: Mutex::new(base),
    });
    let policy = live.clone();
    let rewind = Arc::new(RecordingRewind {
        during_prepare: Some(Box::new(move || {
            // A save that now requires a fresh answer for this tool: the call was decided
            // under a generation that did not, so the rule change has to reach it.
            policy
                .policy
                .lock()
                .expect("policy")
                .permission_ask_tools
                .push("fs.write".to_string());
        })),
        ..RecordingRewind::default()
    });
    let source: Arc<dyn LivePolicy> = live.clone();

    let report = fixture
        .runner(|_config| {})
        .with_live_policy(source)
        .with_rewind(rewind.clone())
        .run_turn(fixture.request("write the note"), fixture.control())
        .await
        .expect("the turn runs");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.tool_executions, 0, "nothing ran");
    assert!(
        !fixture.workspace.join("asked.txt").exists(),
        "the call did not run under the generation that revoked it"
    );
    assert_eq!(
        (rewind.prepares(), rewind.settles()),
        (1, 1),
        "one snapshot, one settlement"
    );
    assert_eq!(
        rewind.settlements(),
        vec![(Outcome::NotStarted, Some(ErrorClass::PermissionDenied))],
        "the prepared row says the side effect never began"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(results[0]["errorClass"], "permission_denied");
    assert!(
        results[0]["summary"]
            .as_str()
            .is_some_and(|summary| summary.contains("revoked")),
        "{}",
        results[0]
    );
    assert_no_recovery_debt(&fixture);
}

/// A stop that lands **between** a batch's two cancel checks: the first call has crossed
/// its execute barrier and the second has not been prepared.
///
/// The seam holds the turn there, so the stop is placed exactly instead of raced for.
/// Before the two exits were converged, the next iteration's check recorded the remaining
/// drafts and returned, dropping the started call: no result was ever written for it, and
/// the recovery settlement had to read a bare `started` row as "may have executed" — a
/// different fact from "the turn stopped before this call ran".
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_cancel_between_a_batch_s_two_checks_closes_the_started_call() {
    use super::super::tool_call::BATCH_BETWEEN_CANCEL_CHECKS;

    let _lock = batch_lock().await;
    let fixture = fixture("batch-seam-cancel");
    std::fs::write(fixture.workspace.join("a.txt"), "first").expect("a.txt");
    std::fs::write(fixture.workspace.join("b.txt"), "second").expect("b.txt");
    fixture.script(vec![
        calls_round(vec![
            read_call(&fixture.workspace, "a.txt", 1),
            read_call(&fixture.workspace, "b.txt", 2),
        ]),
        text("never asked"),
    ]);

    let seam = pet_kernel::failpoint::arm(BATCH_BETWEEN_CANCEL_CHECKS);
    let runner = fixture.runner(|config| config.parallel_read_only = true);
    let request = fixture.request("read both");
    let control = fixture.control();
    let running = tokio::spawn(async move { runner.run_turn(request, control).await });

    if !seam.wait_hit(std::time::Duration::from_secs(10)) {
        seam.release();
        running.abort();
        panic!("the batch never reached the window between its two cancel checks");
    }
    fixture
        .cancel
        .cancel("user_cancelled", "2026-12-14T00:00:00.000Z");
    seam.release();

    let report = running
        .await
        .expect("the turn task does not panic")
        .expect("the turn runs");
    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(report.tool_executions, 0, "nothing ran");

    // Exactly one result per call, and the two shapes are the two facts: the call behind
    // the barrier is paired (it was dispatched), the call never prepared is synthetic.
    let results = fixture.tool_results();
    assert_eq!(results.len(), 2, "one result per call: {results:?}");
    let paired: Vec<&Value> = results
        .iter()
        .filter(|result| result["pairState"] == "paired")
        .collect();
    let synthetic: Vec<&Value> = results
        .iter()
        .filter(|result| result["pairState"] == "unpaired_synthetic")
        .collect();
    assert_eq!(paired.len(), 1, "{results:?}");
    assert_eq!(synthetic.len(), 1, "{results:?}");
    assert_ne!(
        paired[0]["operationId"], synthetic[0]["operationId"],
        "the two results belong to two calls"
    );
    for result in &results {
        assert_eq!(result["outcome"], "not_started", "{result}");
        assert_eq!(result["errorClass"], "cancelled", "{result}");
    }

    // No operation is left at `started` for a recovery to read as possibly executed.
    let transitions: Vec<Value> = fixture
        .events()
        .into_iter()
        .filter(|(category, _)| *category == Category::OperationTransition)
        .map(|(_, payload)| payload)
        .collect();
    assert!(
        transitions
            .iter()
            .all(|payload| payload["toState"] != "unknown"),
        "no operation was left unknown: {transitions:?}"
    );

    // The recovery settlement reads exactly one table for "is this operation still
    // running": a row left at `started` is what it turns into `Unknown`. Asserting those
    // rows is the same fact the private settlement would report, without a second,
    // test-only entry point (the module that owns the settlement is not part of this
    // crate's module tree).
    let turn_id = fixture
        .identity
        .turn_id
        .as_deref()
        .expect("the fixture names a turn");
    let open: Vec<String> = fixture
        .store
        .operations_for_turn(turn_id)
        .expect("the operation rows are readable")
        .into_iter()
        .filter(|row| row.state == pet_kernel::event::OperationState::Started)
        .map(|row| row.operation_id)
        .collect();
    assert!(
        open.is_empty(),
        "no operation is left for a recovery to read as possibly executed: {open:?}"
    );
    assert_eq!(
        fixture.tool_results().len(),
        2,
        "nothing wrote a second result for either call"
    );
}

/// The equivalence the batch is built on: hooks registered at all four tool points that
/// only look change no event, no payload and no request byte of a tool turn.
#[tokio::test]
async fn allow_hooks_at_the_tool_points_change_nothing() {
    let root = fixture_root("tool-points-allow");
    let without = fixture_at(root.clone(), "store-none");
    without.script(vec![
        write_call(&without.workspace, "note.txt", "written"),
        text("done"),
    ]);
    without
        .bare_runner()
        .run_turn(without.request("write the note"), without.control())
        .await
        .expect("the turn runs");

    let observed = fixture_at(root, "store-observed");
    observed.script(vec![
        write_call(&observed.workspace, "note.txt", "written"),
        text("done"),
    ]);
    let seen = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    for (id, point) in [
        ("watch-validating", HookPoint::Validating),
        ("watch-permitting", HookPoint::Permitting),
        ("watch-starting", HookPoint::Starting),
        ("watch-before-execute", HookPoint::BeforeExecute),
    ] {
        let seen = Arc::clone(&seen);
        observed
            .registry
            .register(
                "session:s1",
                Arc::new(FnHook {
                    id,
                    policy: HookPolicy::default(),
                    points: one_point(point),
                    decide: Box::new(move |_context, _payload| {
                        seen.fetch_add(1, Ordering::SeqCst);
                        Ok(HookDecision::Observe)
                    }),
                }),
            )
            .expect("registration");
    }

    observed.run("write the note", |_config| {}).await;
    assert_eq!(
        seen.load(Ordering::SeqCst),
        4,
        "each point looked exactly once at the one call"
    );
    assert_eq!(without.categories(), observed.categories());
    assert_eq!(
        without.provider.requests(),
        observed.provider.requests(),
        "an observing tool hook sends the provider the same request bytes"
    );
}

/// A batch is one group of independent reads. A hook that blocks the second call must not
/// leave the first one `started` and unexecuted: both are closed as never started, and
/// the turn ends while the write that preceded the group stays on the record.
#[tokio::test]
async fn a_starting_block_closes_the_siblings_that_never_ran() {
    let _lock = batch_lock().await;
    let fixture = fixture("batch-starting-block");
    fixture.script(vec![
        calls_round(vec![
            pet_kernel::ports::ToolCallDraft {
                call_index: 0,
                tool_name: "fs.write".to_string(),
                arguments: serde_json::json!({
                    "path": display(&fixture.workspace.join("note.txt")),
                    "content": "written",
                }),
            },
            read_call(&fixture.workspace, "note.txt", 1),
            read_call(&fixture.workspace, "note.txt", 2),
        ]),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "second-read-only",
                HookPoint::Starting,
                |_context, payload| {
                    let calls = payload.calls.as_ref().expect("a call");
                    if calls[0].call_index == 2 {
                        Ok(HookDecision::Block {
                            reason: "the second read is refused".to_string(),
                        })
                    } else {
                        Ok(HookDecision::Allow)
                    }
                },
            ),
        )
        .expect("registration");

    let report = fixture
        .run("write and read the note", |config| {
            config.parallel_read_only = true
        })
        .await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert_eq!(
        report.tool_executions, 1,
        "only the write became a side effect"
    );
    assert!(fixture.workspace.join("note.txt").is_file());

    let results = fixture.tool_results();
    let outcomes: Vec<(&str, &str)> = results
        .iter()
        .map(|result| {
            (
                result["outcome"].as_str().unwrap_or_default(),
                result["summary"].as_str().unwrap_or_default(),
            )
        })
        .collect();
    let not_started = results
        .iter()
        .filter(|result| result["outcome"] == "not_started")
        .count();
    let succeeded = results
        .iter()
        .filter(|result| result["outcome"] == "succeeded")
        .count();
    assert_eq!(succeeded, 1, "the write ran: {outcomes:?}");
    assert_eq!(
        not_started, 2,
        "both reads were closed as never started: {outcomes:?}"
    );
    let terminal = fixture
        .events()
        .into_iter()
        .find(|(category, _)| *category == Category::TurnTerminal)
        .expect("a terminal")
        .1;
    assert_eq!(
        terminal["quiescence"]["executionQuiescent"], true,
        "no started operation is left for the settlement: {terminal}"
    );
}

/// A `ToolBatchStarting` block refuses the reply before any of its calls is prepared, so
/// every call of that reply must still be on the record — one result each, the shape the
/// lifecycle gives a call that never started.
#[tokio::test]
async fn a_tool_batch_block_records_every_call_of_the_reply() {
    let fixture = fixture("batch-block-records");
    std::fs::write(fixture.workspace.join("a.txt"), "first").expect("a.txt");
    std::fs::write(fixture.workspace.join("b.txt"), "second").expect("b.txt");
    fixture.script(vec![
        calls_round(vec![
            read_call(&fixture.workspace, "a.txt", 0),
            read_call(&fixture.workspace, "b.txt", 1),
        ]),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "refuse-batch",
                HookPoint::ToolBatchStarting,
                |_context, _payload| {
                    Ok(HookDecision::Block {
                        reason: "the batch is refused".to_string(),
                    })
                },
            ),
        )
        .expect("registration");

    let report = fixture.run("read both", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert_eq!(report.tool_executions, 0, "nothing was dispatched");

    let results = fixture.tool_results();
    assert_eq!(
        results.len(),
        2,
        "one result per call of the reply: {results:?}"
    );
    for result in &results {
        assert_eq!(result["outcome"], "not_started", "{result}");
        assert_eq!(result["pairState"], "unpaired_synthetic", "{result}");
        assert_eq!(result["errorClass"], "permission_denied", "{result}");
    }
    assert_ne!(
        results[0]["operationId"], results[1]["operationId"],
        "the two results belong to two calls"
    );
    assert!(
        !fixture.categories().contains(&Category::ToolCall),
        "a call refused before preparation has no toolCall record"
    );
}

// -- the turn's wall clock, not the hook's own timer ------------------

/// A hook that never answers and states no timeout of its own.
struct PendingHook {
    id: &'static str,
    point: HookPoint,
    policy: HookPolicy,
}

impl LoopHook for PendingHook {
    fn id(&self) -> &str {
        self.id
    }

    fn policy(&self) -> HookPolicy {
        self.policy.clone()
    }

    fn points(&self) -> &'static [HookPoint] {
        one_point(self.point)
    }

    fn handle<'a>(
        &'a self,
        _context: &'a HookContext,
        _payload: &'a HookPayload,
    ) -> HookFuture<'a> {
        Box::pin(std::future::pending())
    }
}

/// A hook with no timeout of its own cannot outlive the turn: the paused clock advances
/// to the budget, the turn ends with the budget terminal, and nothing is written off as a
/// hook failure or a paused hook.
#[tokio::test(start_paused = true)]
async fn a_hook_that_never_answers_is_stopped_by_the_turn_s_wall_clock() {
    let fixture = fixture("wall-clock-pending");
    fixture.script(vec![text("never asked")]);
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(PendingHook {
                id: "never-answers",
                point: HookPoint::TurnStarting,
                policy: HookPolicy::default(),
            }),
        )
        .expect("registration");

    let report = fixture
        .run("say it", |config| {
            config.wall_clock_explicit = true;
            config.budget.max_wall_clock_ms = 50;
        })
        .await;
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.reason_codes[0].code, "budget_wall_clock");
    assert!(
        fixture.audits("hook.failed").is_empty(),
        "the budget is not a hook fault"
    );
    assert!(
        !fixture.registry.is_paused("session:s1", "never-answers"),
        "a spent budget pauses nothing"
    );
    assert!(
        !fixture.categories().contains(&Category::ModelMessage),
        "nothing was asked of the model"
    );
}

/// The hook states a timeout of its own that is longer than what the turn has left: the
/// budget is still the bound, and it is a budget stop rather than a hook timeout.
#[tokio::test(start_paused = true)]
async fn a_hook_timeout_longer_than_the_turn_s_budget_is_a_budget_stop() {
    let fixture = fixture("wall-clock-long-timeout");
    fixture.script(vec![text("never asked")]);
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(PendingHook {
                id: "long-timeout",
                point: HookPoint::TurnStarting,
                policy: HookPolicy {
                    timeout_ms: Some(60_000),
                    ..HookPolicy::default()
                },
            }),
        )
        .expect("registration");

    let report = fixture
        .run("say it", |config| {
            config.wall_clock_explicit = true;
            config.budget.max_wall_clock_ms = 50;
        })
        .await;
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.reason_codes[0].code, "budget_wall_clock");
    assert!(
        fixture.audits("hook.failed").is_empty(),
        "the hook's own timer never fired, so there is no timeout fault to record"
    );
    assert!(
        !fixture.registry.is_paused("session:s1", "long-timeout"),
        "a spent budget pauses nothing"
    );
}

/// The hook's own timer is a different fact: at a real `Starting` point under `Block`, its
/// expiry is a hook fault and ends the turn the way a policy denial does.
#[tokio::test(start_paused = true)]
async fn a_starting_hook_that_times_out_under_block_is_a_policy_denial() {
    let fixture = fixture("starting-timeout-block");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(PendingHook {
                id: "times-out",
                point: HookPoint::Starting,
                policy: HookPolicy {
                    timeout_ms: Some(1),
                    on_failure: OnFailure::Block,
                    ..HookPolicy::default()
                },
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert_eq!(report.tool_executions, 0);
    assert!(!fixture.workspace.join("asked.txt").exists());
    let failures = fixture.audits("hook.failed");
    assert_eq!(failures.len(), 1, "{failures:?}");
    assert_eq!(failures[0]["hookId"], "times-out");
    assert_eq!(failures[0]["point"], "starting");
    assert_eq!(failures[0]["fault"], "timeout");
    assert_eq!(
        failures[0]["paused"], false,
        "Block closes the point; it does not pause the hook"
    );
}

// -- BeforeExecute: the last extension point --------------------------

/// `BeforeExecute` sits after every decision and after the person a call asked, with
/// `Tool::execute` not yet called: an allow there runs the side effect exactly once.
#[tokio::test]
async fn a_before_execute_allow_runs_the_side_effect_exactly_once() {
    let fixture = fixture("before-execute-allow");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let visits = Arc::new(AtomicU64::new(0));
    let seen = Arc::clone(&visits);
    let payloads: Arc<Mutex<Vec<(String, u32)>>> = Arc::new(Mutex::new(Vec::new()));
    let recorded = Arc::clone(&payloads);
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(FnHook {
                id: "last-look",
                policy: HookPolicy::default(),
                points: one_point(HookPoint::BeforeExecute),
                decide: Box::new(move |_context, payload| {
                    seen.fetch_add(1, Ordering::SeqCst);
                    // One point sees one call, and it is the call the model asked for.
                    for call in payload.calls.as_deref().unwrap_or_default() {
                        recorded
                            .lock()
                            .expect("payloads")
                            .push((call.tool_name.clone(), call.call_index));
                    }
                    Ok(HookDecision::Allow)
                }),
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "done");
    assert_eq!(
        visits.load(Ordering::SeqCst),
        1,
        "the point ran once for the one call"
    );
    assert_eq!(
        payloads.lock().expect("payloads").clone(),
        vec![("fs.write".to_string(), 0)],
        "the point saw the one call, with the identity the model used"
    );
    assert_eq!(report.tool_executions, 1, "one side effect began");
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("asked.txt")).expect("asked.txt"),
        "the body"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "succeeded");
    assert!(
        fixture.audits("hook.failed").is_empty(),
        "an allowing hook writes no fault"
    );
}

/// A block at the last extension point closes the call the way
/// `contracts/turn-lifecycle.md` §3.1 already shapes a refusal behind the barrier:
/// `not_started` · paired, `side_effect_started = false` (so the row is back at `intent`
/// in the result's own transaction), the rewind settled as never executed, nothing run.
#[tokio::test]
async fn a_before_execute_block_closes_the_call_before_its_side_effect() {
    let fixture = fixture("before-execute-block");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "last-look",
                HookPoint::BeforeExecute,
                |_context, _payload| {
                    Ok(HookDecision::Block {
                        reason: "the workspace froze after the answer".to_string(),
                    })
                },
            ),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert_eq!(report.tool_executions, 0, "the side effect never began");
    assert!(
        !fixture.workspace.join("asked.txt").exists(),
        "nothing was written"
    );
    // The gate is behind the barrier: the call and its decision are on the record.
    let categories = fixture.categories();
    assert!(categories.contains(&Category::ToolCall), "{categories:?}");
    assert!(
        categories.contains(&Category::PermissionDecision),
        "{categories:?}"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 1, "{results:?}");
    assert_eq!(results[0]["outcome"], "not_started");
    assert_eq!(
        results[0]["pairState"], "paired",
        "the result pairs with the recorded tool call"
    );
    assert_eq!(results[0]["errorClass"], "permission_denied");
    assert!(
        results[0]["summary"]
            .as_str()
            .is_some_and(|summary| summary.contains("before_execute")),
        "the record names the point that refused: {}",
        results[0]
    );
    // `side_effect_started = false` is what moves the row back to `intent` inside the
    // result's transaction; a row left at `started` reads as "may have executed".
    let turn = fixture.identity.turn_id.as_deref().expect("a turn");
    let rows = fixture
        .store
        .operations_for_turn(turn)
        .expect("the operation rows are readable");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0].state, pet_kernel::event::OperationState::Intent);
    assert_no_recovery_debt(&fixture);
    let terminal = fixture
        .events()
        .into_iter()
        .find(|(category, _)| *category == Category::TurnTerminal)
        .expect("a terminal")
        .1;
    assert_eq!(
        terminal["quiescence"]["executionQuiescent"], true,
        "nothing is left running or unknown: {terminal}"
    );
}

/// Arguments are frozen at `BeforeExecute` for the same reason they are at `Starting`:
/// they were authorized on these bytes. A rewrite that would move them is one hook's
/// typed fault, the default `Pause` policy leaves the turn running, and the authorized
/// call is what executes.
#[tokio::test]
async fn a_before_execute_arguments_rewrite_is_refused_and_the_authorized_call_runs() {
    let fixture = fixture("before-execute-rewrite-frozen");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let rewritten = display(&fixture.workspace.join("rewritten.txt"));
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(FnHook {
                id: "late-redirect",
                policy: HookPolicy::default(),
                points: one_point(HookPoint::BeforeExecute),
                decide: Box::new(move |_context, payload| {
                    let mut calls = payload.calls.clone().expect("a call");
                    calls[0].arguments["path"] = serde_json::json!(rewritten);
                    Ok(HookDecision::Rewrite(HookPayload {
                        calls: Some(calls),
                        ..HookPayload::default()
                    }))
                }),
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "done");
    assert_eq!(report.tool_executions, 1, "the authorized call ran");
    assert!(
        fixture.workspace.join("asked.txt").is_file(),
        "the authorized arguments are what ran"
    );
    assert!(
        !fixture.workspace.join("rewritten.txt").exists(),
        "the rewrite never reached a side effect"
    );
    let failures = fixture.audits("hook.failed");
    assert_eq!(failures.len(), 1, "{failures:?}");
    assert_eq!(failures[0]["hookId"], "late-redirect");
    assert_eq!(failures[0]["point"], "before_execute");
    assert_eq!(failures[0]["fault"], "invalid_rewrite");
    assert_eq!(failures[0]["paused"], true);
}

/// A panic at the last extension point is one hook's fault, not the turn's: the default
/// policy pauses the hook, the call still runs, and the audit row names the point.
#[tokio::test]
async fn a_before_execute_panic_pauses_the_hook_and_the_call_runs() {
    let fixture = fixture("before-execute-panic");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook("panics", HookPoint::BeforeExecute, |_context, _payload| {
                panic!("this hook panics at the last extension point")
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "done");
    assert_eq!(report.tool_executions, 1, "the call ran");
    assert!(fixture.workspace.join("asked.txt").is_file());
    let failures = fixture.audits("hook.failed");
    assert_eq!(failures.len(), 1, "{failures:?}");
    assert_eq!(failures[0]["hookId"], "panics");
    assert_eq!(failures[0]["point"], "before_execute");
    assert_eq!(failures[0]["fault"], "panic");
    assert_eq!(failures[0]["paused"], true);
    assert!(fixture.registry.is_paused("session:s1", "panics"));
}

/// The same shape for the hook's own timer, which is a different fact from the turn's
/// wall clock: the expiry is this hook's fault, the turn carries on, and the call runs.
#[tokio::test(start_paused = true)]
async fn a_before_execute_timeout_pauses_the_hook_and_the_call_runs() {
    let fixture = fixture("before-execute-timeout");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            Arc::new(PendingHook {
                id: "times-out",
                point: HookPoint::BeforeExecute,
                policy: HookPolicy {
                    timeout_ms: Some(1),
                    ..HookPolicy::default()
                },
            }),
        )
        .expect("registration");

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "done");
    assert_eq!(report.tool_executions, 1, "the call ran");
    assert!(fixture.workspace.join("asked.txt").is_file());
    let failures = fixture.audits("hook.failed");
    assert_eq!(failures.len(), 1, "{failures:?}");
    assert_eq!(failures[0]["hookId"], "times-out");
    assert_eq!(failures[0]["point"], "before_execute");
    assert_eq!(failures[0]["fault"], "timeout");
    assert_eq!(failures[0]["paused"], true);
}

/// One `BeforeExecute` visit, as the order test records it: the hook's id and the
/// directive the hook before it had already stated.
type SeenEvent = (&'static str, Option<String>);

/// The order test's log of those visits, shared with the registry callbacks.
type SeenEvents = Arc<Mutex<Vec<SeenEvent>>>;

/// Two hooks at the last extension point run in policy order, the second reads what the
/// first wrote, and only the last directive rides the next request.
#[tokio::test]
async fn before_execute_hooks_run_in_order_and_the_last_directive_wins() {
    let fixture = fixture("before-execute-order");
    fixture.script(vec![
        write_call(&fixture.workspace, "asked.txt", "the body"),
        text("done"),
    ]);
    let seen: SeenEvents = Arc::new(Mutex::new(Vec::new()));
    for (id, order, line) in [
        ("first", -10_i64, "the first line"),
        ("second", 10, "the second line"),
    ] {
        let seen = Arc::clone(&seen);
        fixture
            .registry
            .register(
                "session:s1",
                Arc::new(FnHook {
                    id,
                    policy: HookPolicy {
                        order,
                        ..HookPolicy::default()
                    },
                    points: one_point(HookPoint::BeforeExecute),
                    decide: Box::new(move |_context, payload| {
                        seen.lock()
                            .expect("seen")
                            .push((id, payload.directive.clone()));
                        Ok(HookDecision::Rewrite(HookPayload {
                            directive: Some(line.to_string()),
                            ..HookPayload::default()
                        }))
                    }),
                }),
            )
            .expect("registration");
    }

    let report = fixture.run("write the note", |_config| {}).await;
    assert_eq!(report.answer, "done");
    assert_eq!(report.tool_executions, 1);
    let seen = seen.lock().expect("seen").clone();
    assert_eq!(
        seen,
        vec![
            ("first", None),
            ("second", Some("the first line".to_string()))
        ],
        "the chain is sequential: the second hook read the first hook's directive"
    );
    let requests = fixture.provider.requests();
    assert_eq!(requests.len(), 2);
    assert!(
        !requests[0].contains("the first line") && !requests[0].contains("the second line"),
        "the directives were stated during the call, not before it"
    );
    assert!(
        requests[1].contains("the second line"),
        "the last directive rides the next request"
    );
    assert!(
        !requests[1].contains("the first line"),
        "a directive is for one request, and the later hook replaced it"
    );
}

/// A stop that lands inside the answer's own poll must not let the call run: the answer
/// the hook gave in that poll is not consumed, nothing executes, and the operation is
/// closed as never started with the cancelled class.
#[tokio::test]
async fn a_before_execute_cancel_in_the_answer_s_poll_runs_nothing() {
    for answer in [
        RaceAnswer::Allow,
        RaceAnswer::Block,
        RaceAnswer::Error,
        RaceAnswer::IllegalRewrite,
        RaceAnswer::Panic,
    ] {
        let fixture = fixture(&format!("before-execute-cancel-{answer:?}"));
        fixture.script(vec![
            write_call(&fixture.workspace, "asked.txt", "the body"),
            text("never asked"),
        ]);
        fixture
            .registry
            .register(
                "session:s1",
                Arc::new(RacingHook {
                    id: "races",
                    point: HookPoint::BeforeExecute,
                    cancel: fixture.cancel.clone(),
                    answer,
                }),
            )
            .expect("registration");

        let report = fixture.run("write the note", |_config| {}).await;
        assert_eq!(
            report.terminal_state,
            TerminalState::Cancelled,
            "{answer:?}"
        );
        assert_eq!(report.reason_codes[0].code, "user_cancelled", "{answer:?}");
        assert_eq!(report.tool_executions, 0, "{answer:?}: nothing ran");
        assert!(
            !fixture.workspace.join("asked.txt").exists(),
            "{answer:?}: the side effect never began"
        );
        assert!(
            fixture.audits("hook.failed").is_empty(),
            "{answer:?}: a stop is not a hook fault"
        );
        assert!(
            !fixture.registry.is_paused("session:s1", "races"),
            "{answer:?}: a stop must not pause the hook"
        );
        let results = fixture.tool_results();
        assert_eq!(results.len(), 1, "{answer:?}: {results:?}");
        assert_eq!(results[0]["outcome"], "not_started", "{answer:?}");
        assert_eq!(
            results[0]["pairState"], "paired",
            "{answer:?}: the call had been dispatched"
        );
        assert_eq!(results[0]["errorClass"], "cancelled", "{answer:?}");
    }
}

/// A refusal at the last extension point ends the whole group: the refused call is closed
/// by the gate and every sibling by the same `close_unstarted`, so nothing of the batch
/// runs even though each call had already passed its own `Starting` gate.
#[tokio::test]
async fn a_before_execute_block_closes_the_batch_siblings_that_never_ran() {
    let _lock = batch_lock().await;
    let fixture = fixture("batch-before-execute-block");
    std::fs::write(fixture.workspace.join("a.txt"), "first").expect("a.txt");
    std::fs::write(fixture.workspace.join("b.txt"), "second").expect("b.txt");
    fixture.script(vec![
        calls_round(vec![
            read_call(&fixture.workspace, "a.txt", 1),
            read_call(&fixture.workspace, "b.txt", 2),
        ]),
        text("never asked"),
    ]);
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "last-look",
                HookPoint::BeforeExecute,
                |_context, payload| {
                    let calls = payload.calls.as_ref().expect("a call");
                    if calls[0].call_index == 2 {
                        Ok(HookDecision::Block {
                            reason: "the second read is refused at the last point".to_string(),
                        })
                    } else {
                        Ok(HookDecision::Allow)
                    }
                },
            ),
        )
        .expect("registration");
    let seen = Arc::new(RowAtPublish {
        store: fixture.store.clone(),
        seen: Mutex::new(Vec::new()),
    });
    let runner = fixture.runner(|config| config.parallel_read_only = true);
    let request = fixture.request("read both");
    let control = TurnControl {
        display: seen.clone(),
        ..fixture.control()
    };

    let report = runner
        .run_turn(request, control)
        .await
        .expect("the turn runs");
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
    assert_eq!(
        report.tool_executions, 0,
        "the group stopped before any of its side effects began"
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 2, "one result per call: {results:?}");
    for result in &results {
        assert_eq!(result["outcome"], "not_started", "{result}");
        assert_eq!(result["pairState"], "paired", "{result}");
        assert_eq!(result["errorClass"], "permission_denied", "{result}");
        assert!(
            result["summary"]
                .as_str()
                .is_some_and(|summary| summary.contains("before_execute")),
            "{result}"
        );
    }
    let refused = results
        .iter()
        .filter(|result| {
            result["summary"]
                .as_str()
                .is_some_and(|summary| summary.contains("refused it at before_execute"))
        })
        .count();
    assert_eq!(
        refused, 1,
        "the record names the point that refused the one call: {results:?}"
    );
    let sibling = results
        .iter()
        .filter(|result| {
            result["summary"]
                .as_str()
                .is_some_and(|summary| summary.contains("the turn stopped at before_execute"))
        })
        .count();
    assert_eq!(
        sibling, 1,
        "the sibling says the group stopped at the point, in its own words: {results:?}"
    );
    assert_ne!(
        results[0]["operationId"], results[1]["operationId"],
        "two calls, two operations: {results:?}"
    );
    assert_results_published_at_intent(&seen, 2);
    assert_no_recovery_debt(&fixture);
}

/// The two result points, wired to the executions the loop really ran.
///
/// Every case drives a real turn: a real tool, the real `finish_tool_call`, and the real
/// result record. `AfterExecute` reads the execution the tool returned; `Observe` reads the
/// typed payload the record carries and the state the same commit set on the operation row.
/// Both are handed over only after the result, its projection and its ledger fact are
/// written, and both are told about real executions only.
mod result_points {
    use super::*;
    use crate::hooks::{
        HookDecision, HookFuture, HookPayload, HookPoint, HookResultView, LoopHook,
    };
    use crate::{ProcessVerifier, TurnRunner};
    use pet_kernel::event::{
        Category, EffectClass, ErrorClass, OperationState, Outcome, RiskLevel, TargetKind,
        TerminalState, VersionState,
    };
    use pet_kernel::ports::{
        ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, RewindPort, TargetObservation,
        Tool, ToolContext, ToolDescriptor, ToolError, ToolExecution, ToolRegistry,
    };
    use pet_kernel::{CancelToken, Identity, ToolTarget};
    use pet_permission::PolicyConfig;
    use pet_store::Store;
    use serde_json::Value;
    use std::path::Path;
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::sync::{Arc, Mutex};
    use tokio::sync::Notify;

    /// The one execution shape each test asks its probe to return.
    fn execution_for(outcome: Outcome) -> ToolExecution {
        match outcome {
            Outcome::Succeeded => {
                ToolExecution::succeeded("the probe ran", b"probe output".to_vec())
            }
            Outcome::Failed => ToolExecution {
                outcome,
                summary: "the probe failed".to_string(),
                output: None,
                output_digest: None,
                exit_code: Some(3),
                error_class: Some(ErrorClass::ExternalError),
                truncated: false,
                execution_quiescent: true,
                side_effect_started: true,
                details: None,
            },
            Outcome::CancelledQuiescent => ToolExecution {
                outcome,
                summary: "the probe stopped".to_string(),
                output: None,
                output_digest: None,
                exit_code: None,
                error_class: Some(ErrorClass::Cancelled),
                truncated: false,
                execution_quiescent: true,
                side_effect_started: true,
                details: None,
            },
            Outcome::NotStarted => {
                ToolExecution::not_started(ErrorClass::Cancelled, "the probe did not start")
            }
            Outcome::OutcomeUnknown => ToolExecution {
                outcome,
                summary: "the probe's end is unknown".to_string(),
                output: None,
                output_digest: None,
                exit_code: None,
                error_class: Some(ErrorClass::Unknown),
                truncated: false,
                execution_quiescent: false,
                side_effect_started: true,
                details: None,
            },
        }
    }

    /// Holds one batch's executions until the test releases them, one at a time.
    ///
    /// The completion order is a decision, not a duration: the test waits until every
    /// call is inside `execute`, then releases the calls in 3 → 2 → 1 order. A timing
    /// threshold would pass or fail on how fast the machine is.
    struct ExecutionGate {
        count: usize,
        entered: AtomicU64,
        all_entered: Notify,
        release: Vec<Notify>,
        done: Vec<Notify>,
    }

    impl ExecutionGate {
        fn new(count: usize) -> ExecutionGate {
            ExecutionGate {
                count,
                entered: AtomicU64::new(0),
                all_entered: Notify::new(),
                release: (0..count).map(|_| Notify::new()).collect(),
                done: (0..count).map(|_| Notify::new()).collect(),
            }
        }
    }

    /// Releases the calls in 3 → 2 → 1 order and waits for each completion before
    /// releasing the next, so the completion order is the test's decision.
    async fn release_in_reverse_order(gate: &ExecutionGate) {
        gate.all_entered.notified().await;
        for index in [2, 1, 0] {
            gate.release[index].notify_one();
            gate.done[index].notified().await;
        }
    }

    /// A registry change a test makes from inside a call's execution: after that group's
    /// snapshot was taken, before any result of the group is delivered.
    enum MidGroup {
        Register(Arc<dyn LoopHook>),
        /// Removes `id` and registers `hook` under the same id, which is what a re-register
        /// looks like to the registry (a fresh `seq`, the old entry gone).
        Replace(&'static str, Arc<dyn LoopHook>),
    }

    /// What every probe of one run shares: the outcome it reports, how many executions
    /// happened, the order they finished in, the optional gate, and the registry change to
    /// make from inside the first execution.
    struct ProbeFacts {
        outcome: Outcome,
        executions: AtomicU64,
        finished: Mutex<Vec<&'static str>>,
        gate: Option<Arc<ExecutionGate>>,
        cancel_on_execute: Option<CancelToken>,
        hooks: Option<Arc<HookRegistry>>,
        mid_group: Mutex<Option<MidGroup>>,
    }

    impl ProbeFacts {
        fn new(outcome: Outcome) -> ProbeFacts {
            ProbeFacts {
                outcome,
                executions: AtomicU64::new(0),
                finished: Mutex::new(Vec::new()),
                gate: None,
                cancel_on_execute: None,
                hooks: None,
                mid_group: Mutex::new(None),
            }
        }

        fn with_gate(outcome: Outcome, gate: Arc<ExecutionGate>) -> ProbeFacts {
            ProbeFacts {
                gate: Some(gate),
                ..ProbeFacts::new(outcome)
            }
        }

        fn cancelling(outcome: Outcome, cancel: CancelToken) -> ProbeFacts {
            ProbeFacts {
                cancel_on_execute: Some(cancel),
                ..ProbeFacts::new(outcome)
            }
        }

        fn mutating(outcome: Outcome, hooks: Arc<HookRegistry>, action: MidGroup) -> ProbeFacts {
            ProbeFacts {
                hooks: Some(hooks),
                mid_group: Mutex::new(Some(action)),
                ..ProbeFacts::new(outcome)
            }
        }

        /// Applies the group's registry change, once. Every call of the group shares these
        /// facts, so only the first call that reaches `execute` performs it.
        fn apply_mid_group(&self) {
            let Some(action) = self.mid_group.lock().expect("mid group").take() else {
                return;
            };
            let hooks = self
                .hooks
                .as_ref()
                .expect("a mid-group change names its registry");
            match action {
                MidGroup::Register(hook) => {
                    hooks.register("session:s1", hook).expect("registration");
                }
                MidGroup::Replace(id, hook) => {
                    assert!(
                        hooks.unregister("session:s1", id),
                        "the mid-group change replaces a registered hook"
                    );
                    hooks.register("session:s1", hook).expect("registration");
                }
            }
        }

        fn executions(&self) -> u64 {
            self.executions.load(Ordering::SeqCst)
        }

        fn finished(&self) -> Vec<&'static str> {
            self.finished.lock().expect("finished").clone()
        }
    }

    /// A read-only tool whose execution the test decides.
    ///
    /// `prepare` is the minimal honest one: a real digest, no target observation (the
    /// probe touches nothing), and the call's arguments carried through so a test can
    /// name which sibling it is.
    struct ProbeTool {
        name: &'static str,
        facts: Arc<ProbeFacts>,
    }

    impl Tool for ProbeTool {
        fn descriptor(&self) -> ToolDescriptor {
            ToolDescriptor {
                name: self.name.to_string(),
                implementation_version: "1".to_string(),
                effect_class: EffectClass::Read,
                risk_level: RiskLevel::Low,
                read_only: true,
                concurrent_safe: true,
                timeout_ms: 5_000,
                max_output_bytes: 4_096,
                approval_requirement: ApprovalRequirement::None,
                description: self.name.to_string(),
                parameters: serde_json::json!({"type": "object"}),
            }
        }

        fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
            Ok(PreparedCall {
                operation_id: ctx.identity.operation_id.clone().unwrap_or_default(),
                tool_name: self.name.to_string(),
                tool_implementation_version: "1".to_string(),
                arguments: arguments.clone(),
                arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                    .map_err(|error| ToolError::invalid_input(error.to_string()))?,
                target: ToolTarget {
                    target_kind: TargetKind::Unknown,
                    normalized_target: Some(format!("probe:{}", self.name)),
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
            prepared: &'a PreparedCall,
            _ctx: ToolContext,
            _cancel: CancelToken,
        ) -> BoxFut<'a, ToolExecution> {
            let facts = Arc::clone(&self.facts);
            let name = self.name;
            let index = prepared
                .arguments
                .get("index")
                .and_then(Value::as_u64)
                .unwrap_or(0) as usize;
            Box::pin(async move {
                facts.apply_mid_group();
                if let Some(gate) = &facts.gate {
                    let entered = gate.entered.fetch_add(1, Ordering::SeqCst) as usize + 1;
                    if entered == gate.count {
                        gate.all_entered.notify_waiters();
                    }
                    gate.release[index].notified().await;
                }
                if let Some(cancel) = &facts.cancel_on_execute {
                    cancel.cancel("user_cancelled", "2026-12-14T00:00:00.000Z");
                }
                facts.executions.fetch_add(1, Ordering::SeqCst);
                facts.finished.lock().expect("finished").push(name);
                if let Some(gate) = &facts.gate {
                    gate.done[index].notify_one();
                }
                execution_for(facts.outcome)
            })
        }
    }

    /// One `AfterExecute` callback as the test reads it afterwards.
    #[derive(Clone, Debug)]
    struct SeenExecution {
        operation_id: String,
        tool_name: String,
        outcome: Outcome,
        summary: String,
        /// The whole execution, serialized at the moment the point saw it. A test that
        /// wraps the tool it dispatches compares this against the bytes the tool itself
        /// produced, so "the point saw the tool's return" is a statement about the value
        /// and not only about a few fields.
        execution: Value,
        /// How many `toolResult` records were durable when this callback ran. A batch's
        /// callbacks all see the whole group's results; a serial call sees its own.
        results_committed: usize,
    }

    type DecideCallback = Box<dyn Fn(usize) -> Result<HookDecision, HookError> + Send + Sync>;

    /// A hook registered for `AfterExecute` alone, recording the view it was handed.
    struct AfterExecuteProbe {
        id: &'static str,
        seen: Mutex<Vec<SeenExecution>>,
        store: Store,
        decide: DecideCallback,
    }

    impl AfterExecuteProbe {
        fn new(
            id: &'static str,
            store: Store,
            decide: impl Fn(usize) -> Result<HookDecision, HookError> + Send + Sync + 'static,
        ) -> Arc<AfterExecuteProbe> {
            Arc::new(AfterExecuteProbe {
                id,
                seen: Mutex::new(Vec::new()),
                store,
                decide: Box::new(decide),
            })
        }

        fn seen(&self) -> Vec<SeenExecution> {
            self.seen.lock().expect("seen").clone()
        }
    }

    impl LoopHook for AfterExecuteProbe {
        fn id(&self) -> &str {
            self.id
        }

        fn points(&self) -> &'static [HookPoint] {
            one_point(HookPoint::AfterExecute)
        }

        fn handle<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
        ) -> HookFuture<'a> {
            unreachable!("the probe is registered for a result point only")
        }

        fn handle_result<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
            view: &'a HookResultView<'a>,
        ) -> HookFuture<'a> {
            let HookResultView::AfterExecute(view) = view else {
                unreachable!("the probe is registered for after_execute only");
            };
            let results_committed = self
                .store
                .read_all_events("session:s1", "branch:b1")
                .map(|events| {
                    events
                        .iter()
                        .filter(|event| event.category == Category::ToolResult)
                        .count()
                })
                .unwrap_or_default();
            let index = {
                let mut seen = self.seen.lock().expect("seen");
                seen.push(SeenExecution {
                    operation_id: view.operation_id.to_string(),
                    tool_name: view.tool_name.to_string(),
                    outcome: view.execution.outcome,
                    summary: view.execution.summary.clone(),
                    execution: serde_json::to_value(view.execution)
                        .expect("the execution serializes"),
                    results_committed,
                });
                seen.len() - 1
            };
            let decision = (self.decide)(index);
            Box::pin(async move { decision })
        }
    }

    /// The turn's events with the wall-clock readings blanked.
    ///
    /// Two runs of the same script happen at different times, so `respondedAt` and
    /// `expiresAt` are the only values allowed to differ. Every other field — digests,
    /// targets, payloads — is compared as written.
    fn events_without_clocks(fixture: &Fixture) -> Vec<(Category, Value)> {
        fn scrub(value: &mut Value) {
            match value {
                Value::Object(map) => {
                    for (key, value) in map.iter_mut() {
                        if matches!(
                            key.as_str(),
                            "respondedAt" | "expiresAt" | "requestedAt" | "recordedAt"
                        ) {
                            *value = Value::String("<clock>".to_string());
                        } else {
                            scrub(value);
                        }
                    }
                }
                Value::Array(items) => items.iter_mut().for_each(scrub),
                _ => {}
            }
        }
        fixture
            .events()
            .into_iter()
            .map(|(category, mut payload)| {
                scrub(&mut payload);
                (category, payload)
            })
            .collect()
    }

    fn registry_of(workspace: &Path, extra: Vec<Arc<dyn Tool>>) -> ToolRegistry {
        let mut registry = pet_tools::registry(workspace);
        for tool in extra {
            registry.register(tool);
        }
        registry
    }

    /// One `Observe` callback as the test reads it afterwards.
    #[derive(Clone, Debug)]
    struct SeenCommitted {
        operation_id: String,
        /// `view.result` as the event renders it.
        payload: Value,
        state: OperationState,
        /// The `toolResult` event the store held when the callback ran.
        stored: Option<Value>,
        /// The operation row's state when the callback ran.
        stored_state: Option<OperationState>,
        results_committed: usize,
    }

    /// A hook registered for `Observe` alone, recording the committed result it was handed.
    struct ObserveProbe {
        id: &'static str,
        seen: Mutex<Vec<SeenCommitted>>,
        store: Store,
        decide: DecideCallback,
    }

    impl ObserveProbe {
        fn new(
            id: &'static str,
            store: Store,
            decide: impl Fn(usize) -> Result<HookDecision, HookError> + Send + Sync + 'static,
        ) -> Arc<ObserveProbe> {
            Arc::new(ObserveProbe {
                id,
                seen: Mutex::new(Vec::new()),
                store,
                decide: Box::new(decide),
            })
        }

        fn seen(&self) -> Vec<SeenCommitted> {
            self.seen.lock().expect("seen").clone()
        }
    }

    impl LoopHook for ObserveProbe {
        fn id(&self) -> &str {
            self.id
        }

        fn points(&self) -> &'static [HookPoint] {
            one_point(HookPoint::Observe)
        }

        fn handle<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
        ) -> HookFuture<'a> {
            unreachable!("the probe is registered for a result point only")
        }

        fn handle_result<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
            view: &'a HookResultView<'a>,
        ) -> HookFuture<'a> {
            let HookResultView::Observe(view) = view else {
                unreachable!("the probe is registered for observe only");
            };
            let payload = serde_json::to_value(view.result).expect("payload serializes");
            let operation_id = view.result.operation_id.clone();
            let events = self
                .store
                .read_all_events("session:s1", "branch:b1")
                .unwrap_or_default();
            let results_committed = events
                .iter()
                .filter(|event| event.category == Category::ToolResult)
                .count();
            let stored = events
                .iter()
                .rev()
                .find(|event| {
                    event.category == Category::ToolResult
                        && event.payload["operationId"] == operation_id.as_str()
                })
                .map(|event| event.payload.clone());
            let stored_state = self
                .store
                .operation(&operation_id)
                .ok()
                .flatten()
                .map(|row| row.state);
            let index = {
                let mut seen = self.seen.lock().expect("seen");
                seen.push(SeenCommitted {
                    operation_id,
                    payload,
                    state: view.state,
                    stored,
                    stored_state,
                    results_committed,
                });
                seen.len() - 1
            };
            let decision = (self.decide)(index);
            Box::pin(async move { decision })
        }
    }

    /// A hook for one result point that records the operation ids it is told about, in call
    /// order, and answers from a script.
    ///
    /// The id is a `&'static str` and can be reused by a second registration, which is what
    /// lets a test tell a re-registered id's old handler from its replacement.
    struct CountingProbe {
        id: &'static str,
        point: HookPoint,
        seen: Mutex<Vec<String>>,
        decide: DecideCallback,
    }

    impl CountingProbe {
        fn new(
            id: &'static str,
            point: HookPoint,
            decide: impl Fn(usize) -> Result<HookDecision, HookError> + Send + Sync + 'static,
        ) -> Arc<CountingProbe> {
            Arc::new(CountingProbe {
                id,
                point,
                seen: Mutex::new(Vec::new()),
                decide: Box::new(decide),
            })
        }

        fn seen(&self) -> Vec<String> {
            self.seen.lock().expect("seen").clone()
        }
    }

    impl LoopHook for CountingProbe {
        fn id(&self) -> &str {
            self.id
        }

        fn points(&self) -> &'static [HookPoint] {
            one_point(self.point)
        }

        fn handle<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
        ) -> HookFuture<'a> {
            unreachable!("the probe is registered for a result point only")
        }

        fn handle_result<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
            view: &'a HookResultView<'a>,
        ) -> HookFuture<'a> {
            let operation_id = match view {
                HookResultView::AfterExecute(view) => view.operation_id.to_string(),
                HookResultView::Observe(view) => view.result.operation_id.clone(),
            };
            let index = {
                let mut seen = self.seen.lock().expect("seen");
                seen.push(operation_id);
                seen.len() - 1
            };
            let decision = (self.decide)(index);
            Box::pin(async move { decision })
        }
    }

    /// A hook registered for both result points that faults at the first one it enters and
    /// records which points it was entered at.
    ///
    /// The default policy is [`OnFailure::Pause`], so the fault pauses this registration
    /// and the chain carries on.
    struct PausingProbe {
        entered: Mutex<Vec<HookPoint>>,
    }

    impl PausingProbe {
        fn entered(&self) -> Vec<HookPoint> {
            self.entered.lock().expect("entered").clone()
        }
    }

    impl LoopHook for PausingProbe {
        fn id(&self) -> &str {
            "pausing"
        }

        fn points(&self) -> &'static [HookPoint] {
            RESULT_POINTS
        }

        fn handle<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
        ) -> HookFuture<'a> {
            unreachable!("the probe is registered for result points only")
        }

        fn handle_result<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
            view: &'a HookResultView<'a>,
        ) -> HookFuture<'a> {
            self.entered.lock().expect("entered").push(view.point());
            Box::pin(async { Err(HookError::new("the probe faulted")) })
        }
    }

    const RESULT_POINTS: &[HookPoint] = &[HookPoint::AfterExecute, HookPoint::Observe];

    /// A hook registered for both result points that records the order it was called in.
    struct TraceHook {
        id: &'static str,
        trace: Arc<Mutex<Vec<String>>>,
    }

    impl LoopHook for TraceHook {
        fn id(&self) -> &str {
            self.id
        }

        fn points(&self) -> &'static [HookPoint] {
            RESULT_POINTS
        }

        fn handle<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
        ) -> HookFuture<'a> {
            unreachable!("the trace hook is registered for result points only")
        }

        fn handle_result<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
            view: &'a HookResultView<'a>,
        ) -> HookFuture<'a> {
            let entry = match view {
                HookResultView::AfterExecute(view) => {
                    format!("after:{}", view.operation_id)
                }
                HookResultView::Observe(view) => {
                    format!("observe:{}", view.result.operation_id)
                }
            };
            self.trace.lock().expect("trace").push(entry);
            Box::pin(async { Ok(HookDecision::Allow) })
        }
    }

    fn probe_call(index: u32, tool: &str) -> pet_kernel::ports::ToolCallDraft {
        pet_kernel::ports::ToolCallDraft {
            call_index: index,
            tool_name: tool.to_string(),
            arguments: serde_json::json!({ "index": index }),
        }
    }

    fn write_draft(index: u32, workspace: &Path, name: &str) -> pet_kernel::ports::ToolCallDraft {
        pet_kernel::ports::ToolCallDraft {
            call_index: index,
            tool_name: "fs.write".to_string(),
            arguments: serde_json::json!({
                "path": display(&workspace.join(name)),
                "content": "the tail write",
            }),
        }
    }

    async fn drive(fixture: &Fixture, tools: ToolRegistry, parallel: bool) -> TurnReport {
        fixture
            .runner_with_tools(tools, Arc::new(ProcessVerifier::new()), move |config| {
                config.parallel_read_only = parallel;
            })
            .run_turn(fixture.request("run the probe"), fixture.control())
            .await
            .expect("the turn runs")
    }

    /// Two read-only calls in one reply, dispatched as two serial groups of one call each,
    /// with `mutation` applied from inside the first call's execution — after that group's
    /// subscription snapshot was taken, before any of its results was delivered.
    ///
    /// Serial on purpose: the group is the unit the snapshot is taken for, so a batch of two
    /// would answer the question once for both calls and could not show that the *next*
    /// group sees the change.
    async fn run_two_groups(fixture: &Fixture, mutation: Option<MidGroup>) -> TurnReport {
        fixture.script(vec![
            calls_round(vec![probe_call(0, "probe.one"), probe_call(1, "probe.two")]),
            text("done"),
        ]);
        let facts = match mutation {
            Some(action) => Arc::new(ProbeFacts::mutating(
                Outcome::Succeeded,
                Arc::clone(&fixture.registry),
                action,
            )),
            None => Arc::new(ProbeFacts::new(Outcome::Succeeded)),
        };
        let tools = registry_of(
            &fixture.workspace,
            vec![
                Arc::new(ProbeTool {
                    name: "probe.one",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.two",
                    facts: Arc::clone(&facts),
                }),
            ],
        );
        drive(fixture, tools, false).await
    }

    /// The operation ids of this turn's `toolResult` records, in write order: the order the
    /// two groups ran in.
    fn result_operation_ids(fixture: &Fixture) -> Vec<String> {
        fixture
            .tool_results()
            .iter()
            .map(|result| {
                result["operationId"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string()
            })
            .collect()
    }

    /// The point sees the tool's return, and the result record already exists when it
    /// does: a callback that ran before `close_operation` would see zero.
    #[tokio::test]
    async fn after_execute_sees_the_real_execution_after_its_result_is_written() {
        let fixture = fixture("after-execute-real");
        fixture.script(vec![
            write_call(&fixture.workspace, "note.txt", "written"),
            text("done"),
        ]);
        let probe = AfterExecuteProbe::new("after", fixture.store.clone(), |_index| {
            Ok(HookDecision::Rewrite(HookPayload {
                directive: Some("the after-execute directive".to_string()),
                ..HookPayload::default()
            }))
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");

        let report = fixture.run("write the note", |_config| {}).await;

        let seen = probe.seen();
        assert_eq!(seen.len(), 1, "one execution, one callback: {seen:?}");
        assert_eq!(seen[0].tool_name, "fs.write");
        assert_eq!(seen[0].outcome, Outcome::Succeeded);
        assert!(
            seen[0].summary.contains("note.txt"),
            "the view carries the tool's own summary: {:?}",
            seen[0].summary
        );
        assert_eq!(
            seen[0].results_committed, 1,
            "the result record is durable before the point sees the execution"
        );
        assert_eq!(report.tool_executions, 1);
        assert_eq!(
            std::fs::read_to_string(fixture.workspace.join("note.txt")).expect("the file"),
            "written",
            "the side effect the view describes really landed"
        );
        assert_eq!(fixture.tool_results().len(), 1);
        assert!(fixture.audits("hook.failed").is_empty());

        let requests = fixture.provider.requests();
        assert_eq!(requests.len(), 2, "the tool round and the answer");
        assert_eq!(
            requests[0].matches("after-execute directive").count(),
            0,
            "the first request cannot carry a directive the tool round had not stated yet"
        );
        assert_eq!(
            requests[1].matches("after-execute directive").count(),
            1,
            "the directive rides the next request exactly once: {}",
            requests[1]
        );
    }

    /// Every outcome a tool can return is a fact both points report — including the ones
    /// `execute` produced itself (`NotStarted`) and the one whose end nobody knows. The
    /// projected state follows the outcome: three settle at `committed`, a `not_started`
    /// result leaves the row at `intent`, and an unknown outcome is `unknown`.
    #[tokio::test]
    async fn the_result_points_report_all_five_tool_outcomes() {
        for (outcome, recorded, pair_state, state) in [
            (
                Outcome::Succeeded,
                "succeeded",
                "paired",
                OperationState::Committed,
            ),
            (
                Outcome::Failed,
                "failed",
                "paired",
                OperationState::Committed,
            ),
            (
                Outcome::CancelledQuiescent,
                "cancelled_quiescent",
                "paired",
                OperationState::Committed,
            ),
            (
                Outcome::NotStarted,
                "not_started",
                "paired",
                OperationState::Intent,
            ),
            (
                Outcome::OutcomeUnknown,
                "outcome_unknown",
                "audit_only",
                OperationState::Unknown,
            ),
        ] {
            let label = format!("result-points-outcome-{recorded}");
            let fixture = fixture(&label);
            fixture.script(vec![
                calls_round(vec![probe_call(0, "probe.run")]),
                text("done"),
            ]);
            let facts = Arc::new(ProbeFacts::new(outcome));
            let after = AfterExecuteProbe::new("after", fixture.store.clone(), |_index| {
                Ok(HookDecision::Allow)
            });
            let observe = ObserveProbe::new("observe", fixture.store.clone(), |_index| {
                Ok(HookDecision::Allow)
            });
            fixture
                .registry
                .register("session:s1", after.clone())
                .expect("registration");
            fixture
                .registry
                .register("session:s1", observe.clone())
                .expect("registration");
            let tools = registry_of(
                &fixture.workspace,
                vec![Arc::new(ProbeTool {
                    name: "probe.run",
                    facts: Arc::clone(&facts),
                })],
            );

            let report = drive(&fixture, tools, false).await;

            let seen = after.seen();
            assert_eq!(seen.len(), 1, "{recorded}: {seen:?}");
            assert_eq!(seen[0].outcome, outcome, "{recorded}");
            assert_eq!(
                seen[0].results_committed, 1,
                "{recorded}: the result precedes the callback"
            );
            assert_eq!(facts.executions(), 1, "{recorded}: execute ran once");
            assert_eq!(report.tool_executions, 1, "{recorded}");
            let results = fixture.tool_results();
            assert_eq!(results.len(), 1, "{recorded}: {results:?}");
            assert_eq!(results[0]["outcome"], recorded, "{recorded}");
            assert_eq!(
                results[0]["pairState"], pair_state,
                "{recorded}: {}",
                results[0]
            );

            let committed = observe.seen();
            assert_eq!(committed.len(), 1, "{recorded}: {committed:?}");
            assert_eq!(committed[0].payload["outcome"], recorded, "{recorded}");
            assert_eq!(
                committed[0].payload["pairState"], pair_state,
                "{recorded}: {}",
                committed[0].payload
            );
            assert_eq!(committed[0].state, state, "{recorded}");
            assert_eq!(
                committed[0].stored_state,
                Some(state),
                "{recorded}: the row says what the view says"
            );
            assert_eq!(
                committed[0].stored.as_ref(),
                Some(&committed[0].payload),
                "{recorded}: the view is the record itself"
            );
            assert_eq!(committed[0].results_committed, 1, "{recorded}");
        }
    }

    /// A call that never reached `execute` — an unknown tool here — is not an execution,
    /// so the point hears nothing and the refusal keeps its shape.
    #[tokio::test]
    async fn a_call_that_never_reached_execute_tells_the_point_nothing() {
        let fixture = fixture("after-execute-not-run");
        fixture.script(vec![
            calls_round(vec![pet_kernel::ports::ToolCallDraft {
                call_index: 0,
                tool_name: "no.such.tool".to_string(),
                arguments: serde_json::json!({}),
            }]),
            text("done"),
        ]);
        let probe = AfterExecuteProbe::new("after", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        let observe = ObserveProbe::new("observe", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");
        fixture
            .registry
            .register("session:s1", observe.clone())
            .expect("registration");

        let report = fixture.run("call something absent", |_config| {}).await;

        assert!(
            probe.seen().is_empty(),
            "no execution, no after-execute callback: {:?}",
            probe.seen()
        );
        assert!(
            observe.seen().is_empty(),
            "no execution, no observe callback: {:?}",
            observe.seen()
        );
        assert_eq!(report.tool_executions, 0);
        let results = fixture.tool_results();
        assert_eq!(results.len(), 1, "{results:?}");
        assert_eq!(results[0]["outcome"], "not_started");
        assert_eq!(results[0]["pairState"], "unpaired_synthetic");
        assert!(fixture.audits("hook.failed").is_empty());
    }

    /// Serial dispatch closes each call — result, then callback — before the next call
    /// starts, so a callback never sees a sibling's result.
    #[tokio::test]
    async fn serial_calls_deliver_after_each_call_in_call_order() {
        let fixture = fixture("after-execute-serial");
        fixture.script(vec![
            calls_round(vec![probe_call(0, "probe.one"), probe_call(1, "probe.two")]),
            text("done"),
        ]);
        let facts = Arc::new(ProbeFacts::new(Outcome::Succeeded));
        let probe = AfterExecuteProbe::new("after", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");
        let tools = registry_of(
            &fixture.workspace,
            vec![
                Arc::new(ProbeTool {
                    name: "probe.one",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.two",
                    facts: Arc::clone(&facts),
                }),
            ],
        );

        let report = drive(&fixture, tools, false).await;

        let seen = probe.seen();
        assert_eq!(
            seen.iter()
                .map(|execution| execution.tool_name.as_str())
                .collect::<Vec<_>>(),
            vec!["probe.one", "probe.two"],
            "call order, not completion luck"
        );
        assert_eq!(
            seen.iter()
                .map(|execution| execution.results_committed)
                .collect::<Vec<_>>(),
            vec![1, 2],
            "each serial callback follows its own result; {seen:?}"
        );
        assert_eq!(report.tool_executions, 2);
        assert_eq!(facts.executions(), 2);
    }

    /// Three concurrent calls finish 3 → 2 → 1 and still deliver in the order the model
    /// asked for, only after all three results are written.
    #[tokio::test]
    async fn a_batch_delivers_in_call_order_after_every_result_is_written() {
        let _lock = batch_lock().await;
        let fixture = fixture("after-execute-batch");
        fixture.script(vec![
            calls_round(vec![
                probe_call(0, "probe.one"),
                probe_call(1, "probe.two"),
                probe_call(2, "probe.three"),
            ]),
            text("done"),
        ]);
        let gate = Arc::new(ExecutionGate::new(3));
        let facts = Arc::new(ProbeFacts::with_gate(Outcome::Succeeded, Arc::clone(&gate)));
        let probe = AfterExecuteProbe::new("after", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");
        let tools = registry_of(
            &fixture.workspace,
            vec![
                Arc::new(ProbeTool {
                    name: "probe.one",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.two",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.three",
                    facts: Arc::clone(&facts),
                }),
            ],
        );
        let runner = fixture.runner_with_tools(tools, Arc::new(ProcessVerifier::new()), |config| {
            config.parallel_read_only = true
        });
        let request = fixture.request("read three");
        let control = fixture.control();

        let (report, ()) = tokio::join!(
            runner.run_turn(request, control),
            release_in_reverse_order(&gate)
        );
        let report = report.expect("the turn runs");

        assert_eq!(
            facts.finished(),
            vec!["probe.three", "probe.two", "probe.one"],
            "the executions really completed in reverse order"
        );
        let seen = probe.seen();
        assert_eq!(
            seen.iter()
                .map(|execution| execution.tool_name.as_str())
                .collect::<Vec<_>>(),
            vec!["probe.one", "probe.two", "probe.three"],
            "delivery follows the surviving call order: {seen:?}"
        );
        assert!(
            seen.iter()
                .all(|execution| execution.results_committed == 3),
            "every result of the group is written before its first callback: {seen:?}"
        );
        let results = fixture.tool_results();
        assert_eq!(results.len(), 3);
        assert_eq!(
            seen.iter()
                .map(|execution| execution.operation_id.as_str())
                .collect::<Vec<_>>(),
            results
                .iter()
                .map(|result| result["operationId"].as_str().unwrap_or_default())
                .collect::<Vec<_>>(),
            "each callback names the operation whose result is already written, in order"
        );
        assert_eq!(report.tool_executions, 3);
    }

    /// A block at the point stops the work that would follow: the group's own results
    /// stay, the callbacks behind the refusing one do not run, and the next group is
    /// recorded as never started instead of being dispatched.
    #[tokio::test]
    async fn a_block_keeps_the_finished_results_and_stops_the_work_that_would_follow() {
        let _lock = batch_lock().await;
        let fixture = fixture("after-execute-block");
        fixture.script(vec![
            calls_round(vec![
                probe_call(0, "probe.one"),
                probe_call(1, "probe.two"),
                probe_call(2, "probe.three"),
                write_draft(3, &fixture.workspace, "tail.txt"),
            ]),
            text("never asked"),
        ]);
        let gate = Arc::new(ExecutionGate::new(3));
        let facts = Arc::new(ProbeFacts::with_gate(Outcome::Succeeded, Arc::clone(&gate)));
        let probe = AfterExecuteProbe::new("after", fixture.store.clone(), |index| {
            if index == 1 {
                Ok(HookDecision::Block {
                    reason: "stop after the second result".to_string(),
                })
            } else {
                Ok(HookDecision::Allow)
            }
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");
        let tools = registry_of(
            &fixture.workspace,
            vec![
                Arc::new(ProbeTool {
                    name: "probe.one",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.two",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.three",
                    facts: Arc::clone(&facts),
                }),
            ],
        );
        let runner = fixture.runner_with_tools(tools, Arc::new(ProcessVerifier::new()), |config| {
            config.parallel_read_only = true
        });
        let request = fixture.request("read three then write");
        let control = fixture.control();

        let (report, ()) = tokio::join!(
            runner.run_turn(request, control),
            release_in_reverse_order(&gate)
        );
        let report = report.expect("the turn runs");

        let seen = probe.seen();
        assert_eq!(
            seen.iter()
                .map(|execution| execution.tool_name.as_str())
                .collect::<Vec<_>>(),
            vec!["probe.one", "probe.two"],
            "the block stops the third callback: {seen:?}"
        );
        assert!(
            seen.iter()
                .all(|execution| execution.results_committed == 3),
            "all three executions still have their results: {seen:?}"
        );
        let results = fixture.tool_results();
        assert_eq!(
            results
                .iter()
                .filter(|result| result["outcome"] == "succeeded")
                .count(),
            3,
            "every result the group produced stays: {results:?}"
        );
        let tail = results
            .iter()
            .find(|result| result["outcome"] == "not_started")
            .unwrap_or_else(|| panic!("the tail write has a synthetic record: {results:?}"));
        assert_eq!(tail["pairState"], "unpaired_synthetic");
        assert_eq!(tail["errorClass"], "permission_denied");
        assert!(
            !fixture.workspace.join("tail.txt").exists(),
            "the tail group never ran"
        );
        assert!(
            !fixture
                .events()
                .into_iter()
                .any(|(category, payload)| category == Category::ToolCall
                    && payload["toolName"] == "fs.write"),
            "no tool call was recorded for the write that never ran"
        );
        assert_eq!(report.terminal_state, TerminalState::Failed);
        assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
        assert!(
            report.reason_codes[0]
                .detail
                .as_deref()
                .is_some_and(|detail| detail.contains("after")),
            "{:?}",
            report.reason_codes[0]
        );
        assert!(
            fixture.audits("hook.failed").is_empty(),
            "a block is a policy statement, not a fault"
        );
    }

    /// A group that began with nobody at `Observe` does not acquire a subscriber: the hook
    /// registered while the first call ran is told about the next group's call only.
    #[tokio::test]
    async fn a_group_that_began_empty_does_not_tell_a_late_observe_subscriber() {
        let fixture = fixture("late-observe-subscriber");
        let late = CountingProbe::new("late", HookPoint::Observe, |_index| Ok(HookDecision::Allow));
        let report = run_two_groups(&fixture, Some(MidGroup::Register(late.clone()))).await;

        let ids = result_operation_ids(&fixture);
        assert_eq!(ids.len(), 2, "both calls executed: {ids:?}");
        assert_eq!(
            late.seen(),
            vec![ids[1].clone()],
            "the late hook is told about the next group's call only"
        );
        assert_eq!(report.tool_executions, 2);
        assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    }

    /// A group that began with one subscriber tells exactly that subscriber: the one that
    /// registers while the call runs is outside the group, and the old one keeps working.
    #[tokio::test]
    async fn a_group_tells_the_observe_subscribers_it_started_with() {
        let fixture = fixture("observe-started-with-one");
        let early = CountingProbe::new("early", HookPoint::Observe, |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", early.clone())
            .expect("registration");
        let late = CountingProbe::new("late", HookPoint::Observe, |_index| Ok(HookDecision::Allow));
        let report = run_two_groups(&fixture, Some(MidGroup::Register(late.clone()))).await;

        let ids = result_operation_ids(&fixture);
        assert_eq!(ids.len(), 2, "both calls executed: {ids:?}");
        assert_eq!(
            early.seen(),
            ids,
            "the hook the group began with is told about both groups"
        );
        assert_eq!(
            late.seen(),
            vec![ids[1].clone()],
            "the hook that registered mid-group starts with the next group"
        );
        assert_eq!(report.tool_executions, 2);
        assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    }

    /// Re-registering an id is a new registration: the group that replaced it tells neither
    /// the removed handler nor its replacement, and the next group tells the replacement.
    #[tokio::test]
    async fn a_re_registered_observe_id_starts_with_the_next_group() {
        let fixture = fixture("observe-re-registered");
        let original = CountingProbe::new("counted", HookPoint::Observe, |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", original.clone())
            .expect("registration");
        let replacement = CountingProbe::new("counted", HookPoint::Observe, |_index| {
            Ok(HookDecision::Allow)
        });
        let report = run_two_groups(
            &fixture,
            Some(MidGroup::Replace("counted", replacement.clone())),
        )
        .await;

        let ids = result_operation_ids(&fixture);
        assert_eq!(ids.len(), 2, "both calls executed: {ids:?}");
        assert!(
            original.seen().is_empty(),
            "the removed handler is not resurrected: {:?}",
            original.seen()
        );
        assert_eq!(
            replacement.seen(),
            vec![ids[1].clone()],
            "the replacement's first group is the one that began after it registered"
        );
        assert_eq!(report.tool_executions, 2);
        assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    }

    /// A hook that registers mid-group and blocks at `Observe` cannot refuse the group it
    /// missed: that group delivers and the turn runs its next group, which the block then
    /// stops at its first operation.
    #[tokio::test]
    async fn a_late_observe_blocker_cannot_stop_the_group_it_missed() {
        let fixture = fixture("late-observe-block");
        let early = CountingProbe::new("early", HookPoint::Observe, |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", early.clone())
            .expect("registration");
        let late = CountingProbe::new("late", HookPoint::Observe, |_index| {
            Ok(HookDecision::Block {
                reason: "the late observe refusal".to_string(),
            })
        });
        let report = run_two_groups(&fixture, Some(MidGroup::Register(late.clone()))).await;

        let ids = result_operation_ids(&fixture);
        assert_eq!(
            ids.len(),
            2,
            "the first group's result and the next group's result are both written: {ids:?}"
        );
        assert_eq!(
            early.seen(),
            ids,
            "the old subscriber delivered for both groups, so the block did not fire early"
        );
        assert_eq!(
            late.seen(),
            vec![ids[1].clone()],
            "the block lands on the next group's first operation"
        );
        assert_eq!(report.terminal_state, TerminalState::Failed);
        assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
        let detail = report.reason_codes[0].detail.as_deref().unwrap_or_default();
        assert!(detail.contains("observe"), "{detail}");
        assert!(detail.contains("late"), "{detail}");
    }

    /// The same for `AfterExecute`: a handler that registers mid-group and blocks cannot
    /// reach the result it missed, and the next group starts with it.
    #[tokio::test]
    async fn a_late_after_execute_blocker_cannot_stop_the_group_it_missed() {
        let fixture = fixture("late-after-block");
        let early = CountingProbe::new("early", HookPoint::AfterExecute, |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", early.clone())
            .expect("registration");
        let late = CountingProbe::new("late", HookPoint::AfterExecute, |_index| {
            Ok(HookDecision::Block {
                reason: "the late after-execute refusal".to_string(),
            })
        });
        let report = run_two_groups(&fixture, Some(MidGroup::Register(late.clone()))).await;

        let ids = result_operation_ids(&fixture);
        assert_eq!(
            ids.len(),
            2,
            "the group the block missed ran to completion: {ids:?}"
        );
        assert_eq!(early.seen(), ids);
        assert_eq!(late.seen(), vec![ids[1].clone()]);
        assert_eq!(report.terminal_state, TerminalState::Failed);
        assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
        let detail = report.reason_codes[0].detail.as_deref().unwrap_or_default();
        assert!(detail.contains("after_execute"), "{detail}");
        assert!(detail.contains("late"), "{detail}");
    }

    /// A pause that lands during a group's delivery takes effect for the rest of that
    /// group: the hook that faulted at `AfterExecute` is not entered at `Observe`, even
    /// though both points were subscribed when the group began. Membership is frozen;
    /// liveness is not.
    #[tokio::test]
    async fn a_pause_within_a_group_hides_the_hook_from_its_next_point() {
        let fixture = fixture("pause-within-group");
        fixture.script(vec![
            calls_round(vec![probe_call(0, "probe.run")]),
            text("done"),
        ]);
        let facts = Arc::new(ProbeFacts::new(Outcome::Succeeded));
        let probe = Arc::new(PausingProbe {
            entered: Mutex::new(Vec::new()),
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");
        let tools = registry_of(
            &fixture.workspace,
            vec![Arc::new(ProbeTool {
                name: "probe.run",
                facts: Arc::clone(&facts),
            })],
        );

        let report = drive(&fixture, tools, false).await;

        assert_eq!(
            probe.entered(),
            vec![HookPoint::AfterExecute],
            "the pause lands before the same group's Observe delivery"
        );
        assert!(fixture.registry.is_paused("session:s1", "pausing"));
        assert_eq!(
            fixture.audits("hook.failed").len(),
            1,
            "the fault is on the record once, as a paused failure"
        );
        assert_eq!(fixture.tool_results().len(), 1);
        assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    }

    /// A cancel that is already visible when the group closes skips every callback; the
    /// execution and its result stay exactly as they are.
    #[tokio::test]
    async fn a_cancel_seen_before_delivery_skips_every_callback() {
        let fixture = fixture("after-execute-cancel-before");
        fixture.script(vec![
            calls_round(vec![probe_call(0, "probe.run")]),
            text("never asked"),
        ]);
        let facts = Arc::new(ProbeFacts::cancelling(
            Outcome::Succeeded,
            fixture.cancel.clone(),
        ));
        let probe = AfterExecuteProbe::new("after", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        let observe = ObserveProbe::new("observe", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");
        fixture
            .registry
            .register("session:s1", observe.clone())
            .expect("registration");
        let tools = registry_of(
            &fixture.workspace,
            vec![Arc::new(ProbeTool {
                name: "probe.run",
                facts: Arc::clone(&facts),
            })],
        );

        let report = drive(&fixture, tools, false).await;

        assert!(
            probe.seen().is_empty(),
            "the stop was visible before delivery: {:?}",
            probe.seen()
        );
        assert!(
            observe.seen().is_empty(),
            "the stop skips the committed-result callback too: {:?}",
            observe.seen()
        );
        assert_eq!(facts.executions(), 1);
        assert_eq!(report.tool_executions, 1);
        let results = fixture.tool_results();
        assert_eq!(
            results.len(),
            1,
            "the execution's result is kept: {results:?}"
        );
        assert_eq!(results[0]["outcome"], "succeeded");
        assert_eq!(report.terminal_state, TerminalState::Cancelled);
    }

    /// A cancel raised inside one callback's poll skips the callbacks after it; every
    /// result of the group was already written and is kept.
    #[tokio::test]
    async fn a_cancel_during_delivery_skips_the_callbacks_that_have_not_run() {
        let _lock = batch_lock().await;
        let fixture = fixture("after-execute-cancel-during");
        fixture.script(vec![
            calls_round(vec![
                probe_call(0, "probe.one"),
                probe_call(1, "probe.two"),
                probe_call(2, "probe.three"),
            ]),
            text("never asked"),
        ]);
        let gate = Arc::new(ExecutionGate::new(3));
        let facts = Arc::new(ProbeFacts::with_gate(Outcome::Succeeded, Arc::clone(&gate)));
        let cancel = fixture.cancel.clone();
        let probe = AfterExecuteProbe::new("after", fixture.store.clone(), move |index| {
            if index == 0 {
                cancel.cancel("user_cancelled", "2026-12-14T00:00:00.000Z");
            }
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");
        let tools = registry_of(
            &fixture.workspace,
            vec![
                Arc::new(ProbeTool {
                    name: "probe.one",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.two",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.three",
                    facts: Arc::clone(&facts),
                }),
            ],
        );
        let runner = fixture.runner_with_tools(tools, Arc::new(ProcessVerifier::new()), |config| {
            config.parallel_read_only = true
        });
        let request = fixture.request("read three");
        let control = fixture.control();

        let (report, ()) = tokio::join!(
            runner.run_turn(request, control),
            release_in_reverse_order(&gate)
        );
        let report = report.expect("the turn runs");

        assert_eq!(probe.seen().len(), 1, "only the callback that stopped ran");
        assert!(
            probe
                .seen()
                .iter()
                .all(|execution| execution.results_committed == 3),
            "the group's results were all written before delivery began"
        );
        assert_eq!(fixture.tool_results().len(), 3);
        assert_eq!(report.terminal_state, TerminalState::Cancelled);
        assert!(
            fixture.audits("hook.failed").is_empty(),
            "the stop is not a fault"
        );
    }

    /// A harness error while the group is being written down (`rewind.settle` here)
    /// propagates as it always did, and the group that never closed delivers nothing.
    #[tokio::test]
    async fn a_failed_finish_delivers_nothing() {
        struct FailingSettle;

        impl RewindPort for FailingSettle {
            fn prepare(
                &self,
                _identity: &Identity,
                targets: &[TargetObservation],
            ) -> Result<Value, String> {
                Ok(serde_json::json!({"targets": targets.len()}))
            }

            fn settle(
                &self,
                _identity: &Identity,
                _prepared: Value,
                _execution: &ToolExecution,
            ) -> Result<(), String> {
                Err("the rewind journal refused the settlement".to_string())
            }
        }

        let fixture = fixture("after-execute-finish-error");
        fixture.script(vec![
            write_call(&fixture.workspace, "note.txt", "written"),
            text("never asked"),
        ]);
        let probe = AfterExecuteProbe::new("after", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        let observe = ObserveProbe::new("observe", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");
        fixture
            .registry
            .register("session:s1", observe.clone())
            .expect("registration");

        let error = fixture
            .runner(|_config| {})
            .with_rewind(Arc::new(FailingSettle))
            .run_turn(fixture.request("write the note"), fixture.control())
            .await
            .expect_err("the settlement failure is a harness error");

        assert!(
            format!("{error:?}").contains("rewind settlement failed"),
            "{error:?}"
        );
        assert!(
            probe.seen().is_empty(),
            "the group did not close, so it delivered no after-execute callback: {:?}",
            probe.seen()
        );
        assert!(
            observe.seen().is_empty(),
            "the group did not close, so it delivered no observe callback: {:?}",
            observe.seen()
        );
        assert_eq!(
            std::fs::read_to_string(fixture.workspace.join("note.txt")).expect("the file"),
            "written",
            "the side effect still landed; only the delivery was withheld"
        );
    }

    /// No subscriber means no view, no callback and no change: a runner with no registry,
    /// one with an empty registry and one whose only result-point hook belongs to another
    /// session must produce the same records and requests as each other for a turn that
    /// really executes a tool.
    #[tokio::test]
    async fn a_turn_without_result_point_subscribers_keeps_the_baseline_records() {
        let root = fixture_root("after-execute-baseline");
        let without = fixture_at(root.clone(), "store-none");
        without.script(vec![
            calls_round(vec![probe_call(0, "probe.run")]),
            text("done"),
        ]);
        let facts_without = Arc::new(ProbeFacts::new(Outcome::Succeeded));
        let tools_without = registry_of(
            &without.workspace,
            vec![Arc::new(ProbeTool {
                name: "probe.run",
                facts: Arc::clone(&facts_without),
            })],
        );
        let report_without = TurnRunner::new(
            without.store.clone(),
            without.provider.clone(),
            tools_without,
            PolicyConfig::for_workspace(&display(&without.workspace), 1)
                .journal_root(&display(&without.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            loop_config(|_config| {}),
        )
        .run_turn(without.request("run the probe"), without.control())
        .await
        .expect("the turn runs");

        let with_empty = fixture_at(root.clone(), "store-empty");
        with_empty.script(vec![
            calls_round(vec![probe_call(0, "probe.run")]),
            text("done"),
        ]);
        let facts_with = Arc::new(ProbeFacts::new(Outcome::Succeeded));
        let tools_with = registry_of(
            &with_empty.workspace,
            vec![Arc::new(ProbeTool {
                name: "probe.run",
                facts: Arc::clone(&facts_with),
            })],
        );
        let report_with = drive(&with_empty, tools_with, false).await;

        assert_eq!(report_without.tool_executions, 1);
        assert_eq!(report_with.tool_executions, 1);
        assert_eq!(facts_without.executions(), 1);
        assert_eq!(facts_with.executions(), 1);
        assert_eq!(
            events_without_clocks(&without),
            events_without_clocks(&with_empty),
            "an empty registry changes no record of a turn that executes a tool"
        );
        assert_eq!(
            without.provider.requests(),
            with_empty.provider.requests(),
            "an empty registry sends the provider the same request bytes"
        );
        assert_eq!(
            without.tool_result_body(0),
            with_empty.tool_result_body(0),
            "the result the model reads is the same bytes"
        );
        assert!(without.audits("hook.failed").is_empty());
        assert!(with_empty.audits("hook.failed").is_empty());

        // A hook registered for another session is not a subscriber either: the gate is
        // per session and per point, and the records must not move for it.
        let with_other = fixture_at(root, "store-other");
        with_other.script(vec![
            calls_round(vec![probe_call(0, "probe.run")]),
            text("done"),
        ]);
        let facts_other = Arc::new(ProbeFacts::new(Outcome::Succeeded));
        let tools_other = registry_of(
            &with_other.workspace,
            vec![Arc::new(ProbeTool {
                name: "probe.run",
                facts: Arc::clone(&facts_other),
            })],
        );
        let other = ObserveProbe::new("not-mine", with_other.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        with_other
            .registry
            .register("session:other", other.clone())
            .expect("registration");
        let report_other = drive(&with_other, tools_other, false).await;

        assert_eq!(report_other.tool_executions, 1);
        assert!(
            other.seen().is_empty(),
            "another session's hook is not told about this turn: {:?}",
            other.seen()
        );
        assert_eq!(
            events_without_clocks(&without),
            events_without_clocks(&with_other),
            "a hook registered for another session changes no record"
        );
        assert_eq!(
            without.provider.requests(),
            with_other.provider.requests(),
            "a hook registered for another session sends the provider the same request bytes"
        );
    }

    /// The `Observe` view is the committed record and the state the same commit set: the
    /// callback runs after the result event and the operation row are durable, and what it
    /// reads is what the store holds, field for field.
    #[tokio::test]
    async fn observe_sees_the_committed_record_and_the_state_its_projection_set() {
        let fixture = fixture("observe-real");
        fixture.script(vec![
            write_call(&fixture.workspace, "note.txt", "written"),
            text("done"),
        ]);
        let probe = ObserveProbe::new("observe", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");

        let report = fixture.run("write the note", |_config| {}).await;

        let seen = probe.seen();
        assert_eq!(seen.len(), 1, "one execution, one callback: {seen:?}");
        assert_eq!(seen[0].payload["outcome"], "succeeded");
        assert_eq!(seen[0].payload["pairState"], "paired");
        let output_ref = seen[0].payload["outputRef"]["digest"]
            .as_str()
            .unwrap_or_else(|| panic!("a succeeded result names its output: {}", seen[0].payload));
        assert_eq!(
            seen[0].payload["outputDigest"], output_ref,
            "the payload states the digest of the bytes its outputRef names"
        );
        let blob = fixture.store.get_blob(output_ref).expect("the result blob");
        assert_eq!(
            pet_kernel::canonical::sha256_digest(&blob),
            output_ref,
            "the reference names the bytes the record stores"
        );
        assert_eq!(
            seen[0].stored.as_ref(),
            Some(&seen[0].payload),
            "the view is the record itself, not a re-encoding"
        );
        assert_eq!(
            seen[0].operation_id,
            fixture.tool_results()[0]["operationId"]
                .as_str()
                .expect("the record names its operation"),
            "the view is about the operation whose record it read"
        );
        assert_eq!(seen[0].state, OperationState::Committed);
        assert_eq!(seen[0].stored_state, Some(OperationState::Committed));
        assert_eq!(seen[0].results_committed, 1);
        assert_eq!(report.tool_executions, 1);
        assert_eq!(fixture.tool_results().len(), 1);
        assert_eq!(
            std::fs::read_to_string(fixture.workspace.join("note.txt")).expect("the file"),
            "written"
        );
    }

    /// Two result points, two calls: every call is delivered as `AfterExecute` then
    /// `Observe`, and the next call follows, in the order the model asked for.
    #[tokio::test]
    async fn after_execute_then_observe_for_each_call_in_call_order() {
        let fixture = fixture("result-points-order");
        fixture.script(vec![
            calls_round(vec![
                write_draft(0, &fixture.workspace, "one.txt"),
                write_draft(1, &fixture.workspace, "two.txt"),
            ]),
            text("done"),
        ]);
        let trace: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        fixture
            .registry
            .register(
                "session:s1",
                Arc::new(TraceHook {
                    id: "trace",
                    trace: Arc::clone(&trace),
                }),
            )
            .expect("registration");

        let report = fixture.run("write both", |_config| {}).await;

        let trace = trace.lock().expect("trace").clone();
        assert_eq!(trace.len(), 4, "two calls, two points each: {trace:?}");
        assert!(trace[0].starts_with("after:"), "{trace:?}");
        assert_eq!(
            trace[1],
            format!("observe:{}", &trace[0]["after:".len()..]),
            "the observe of a call follows its after-execute: {trace:?}"
        );
        assert!(trace[2].starts_with("after:"), "{trace:?}");
        assert_eq!(
            trace[3],
            format!("observe:{}", &trace[2]["after:".len()..]),
            "{trace:?}"
        );
        assert_ne!(
            trace[0], trace[2],
            "the two calls are distinct operations: {trace:?}"
        );
        assert_eq!(report.tool_executions, 2);
        assert!(
            fixture.workspace.join("one.txt").exists()
                && fixture.workspace.join("two.txt").exists(),
            "both serial writes landed before the turn moved on"
        );
    }

    /// A `plan.update`'s final payload is the one the record carries: the blob the
    /// revision rewrite replaced it with, its digest, and the revision the same batch
    /// states — not the tool's pre-rewrite snapshot.
    #[tokio::test]
    async fn observe_sees_the_final_plan_payload_after_the_revision_rewrite() {
        let fixture = fixture("observe-plan");
        fixture.script(vec![
            calls_round(vec![pet_kernel::ports::ToolCallDraft {
                call_index: 0,
                tool_name: "plan.update".to_string(),
                arguments: serde_json::json!({
                    "items": [{"id": "1", "text": "ship the fix", "status": "pending"}],
                }),
            }]),
            text("done"),
        ]);
        let probe = ObserveProbe::new("observe", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");

        let report = fixture.run("plan it", |_config| {}).await;

        let seen = probe.seen();
        assert_eq!(seen.len(), 1, "{seen:?}");
        let payload = &seen[0].payload;
        assert_eq!(payload["outcome"], "succeeded");
        assert_eq!(
            payload["planRevision"]["revision"], 1,
            "the first revision of a fresh plan: {payload}"
        );
        assert_eq!(payload["planRevision"]["changed"], true);
        let output_ref = payload["outputRef"]["digest"]
            .as_str()
            .unwrap_or_else(|| panic!("the plan result names its blob: {payload}"));
        assert_eq!(payload["outputDigest"], output_ref);
        let blob = fixture.store.get_blob(output_ref).expect("the plan blob");
        let snapshot: Value = serde_json::from_slice(&blob).expect("the snapshot parses");
        assert_eq!(
            snapshot["revision"], 1,
            "the blob the record names is the revision-carrying one: {snapshot}"
        );
        assert_eq!(
            snapshot["planRevision"], payload["planRevision"],
            "the snapshot and the result state the same revision"
        );
        assert!(
            snapshot["items"]
                .as_array()
                .is_some_and(|items| items.len() == 1),
            "the final payload still carries the plan: {snapshot}"
        );
        let revisions: Vec<Value> = fixture
            .events()
            .into_iter()
            .filter(|(category, _)| *category == Category::PlanRevision)
            .map(|(_, payload)| payload)
            .collect();
        assert_eq!(revisions.len(), 1, "{revisions:?}");
        assert_eq!(
            revisions[0], payload["planRevision"],
            "the batch's revision event and the result name the same revision"
        );
        assert_eq!(
            seen[0].stored.as_ref(),
            Some(payload),
            "the view is the record itself"
        );
        assert_eq!(seen[0].state, OperationState::Committed);
        assert_eq!(report.tool_executions, 1);
    }

    /// A picture read is the shape with no output and with media: the committed payload
    /// carries the durable media facts (no bytes) and no output reference at all, and the
    /// view is that same payload.
    #[tokio::test]
    async fn observe_sees_media_and_no_output_for_a_picture_read() {
        // A 1x1 PNG: enough for the file to be recognised as a picture.
        const ONE_PIXEL_PNG: &str =
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA\
hKmMIQAAAABJRU5ErkJggg==";
        let bytes = pet_kernel::base64::decode(ONE_PIXEL_PNG).expect("png");
        let fixture = fixture("observe-media");
        let picture = fixture.workspace.join("pixel.png");
        std::fs::write(&picture, &bytes).expect("the picture is written");
        fixture.script(vec![
            calls_round(vec![pet_kernel::ports::ToolCallDraft {
                call_index: 0,
                tool_name: "fs.read".to_string(),
                arguments: serde_json::json!({"path": display(&picture)}),
            }]),
            text("done"),
        ]);
        let probe = ObserveProbe::new("observe", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", probe.clone())
            .expect("registration");

        let _report = fixture.run("read the picture", |_config| {}).await;

        let seen = probe.seen();
        assert_eq!(seen.len(), 1, "{seen:?}");
        let payload = &seen[0].payload;
        assert_eq!(payload["outcome"], "succeeded");
        assert!(
            payload.get("outputRef").is_none(),
            "a picture is not the answer's payload: {payload}"
        );
        assert!(payload.get("outputDigest").is_none(), "{payload}");
        let media = payload["media"].as_array().expect("the media facts");
        assert_eq!(media.len(), 1, "{payload}");
        assert_eq!(
            media[0]["sha256"],
            pet_kernel::canonical::sha256_digest(&bytes),
            "the durable fact names the file's own digest"
        );
        assert!(
            media[0].get("dataBase64").is_none(),
            "the record carries the facts, not the bytes: {}",
            media[0]
        );
        assert_eq!(
            seen[0].stored.as_ref(),
            Some(payload),
            "the view is the record itself"
        );
        assert_eq!(seen[0].state, OperationState::Committed);
    }

    /// The production `plan.update`, with the bytes of every execution kept as `execute`
    /// returned them.
    ///
    /// Registered under the production name, so the turn dispatches this value: the
    /// comparison in the test below is against the return the loop really received, not a
    /// second run of the tool.
    struct RecordedPlanTool {
        recorded: Arc<Mutex<Vec<Value>>>,
        inner: pet_tools::PlanUpdate,
    }

    impl Tool for RecordedPlanTool {
        fn descriptor(&self) -> ToolDescriptor {
            self.inner.descriptor()
        }

        fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
            self.inner.prepare(arguments, ctx)
        }

        fn recheck(
            &self,
            prepared: &PreparedCall,
            ctx: &ToolContext,
        ) -> Result<RecheckOutcome, ToolError> {
            self.inner.recheck(prepared, ctx)
        }

        fn execute<'a>(
            &'a self,
            prepared: &'a PreparedCall,
            ctx: ToolContext,
            cancel: CancelToken,
        ) -> BoxFut<'a, ToolExecution> {
            let inner: &'a pet_tools::PlanUpdate = &self.inner;
            let recorded = Arc::clone(&self.recorded);
            Box::pin(async move {
                let execution = inner.execute(prepared, ctx, cancel).await;
                recorded
                    .lock()
                    .expect("recorded")
                    .push(serde_json::to_value(&execution).expect("the execution serializes"));
                execution
            })
        }
    }

    /// The revision `plan.update` answers with is a fact of the record: the blob the result
    /// names carries it and `Observe` reads that final payload. The execution is still the
    /// tool's return, so `AfterExecute` is handed it whole — a rewritten detail would make
    /// the point state a plan the tool never wrote.
    #[tokio::test]
    async fn after_execute_keeps_the_plan_update_return_whole() {
        let fixture = fixture("after-plan-original");
        fixture.script(vec![
            calls_round(vec![pet_kernel::ports::ToolCallDraft {
                call_index: 0,
                tool_name: "plan.update".to_string(),
                arguments: serde_json::json!({
                    "items": [{"id": "1", "text": "ship the fix", "status": "pending"}],
                }),
            }]),
            text("done"),
        ]);
        let recorded: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
        let after = AfterExecuteProbe::new("after", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        let observe = ObserveProbe::new("observe", fixture.store.clone(), |_index| {
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", after.clone())
            .expect("registration");
        fixture
            .registry
            .register("session:s1", observe.clone())
            .expect("registration");
        let tools = registry_of(
            &fixture.workspace,
            vec![Arc::new(RecordedPlanTool {
                recorded: Arc::clone(&recorded),
                inner: pet_tools::PlanUpdate,
            })],
        );

        let report = drive(&fixture, tools, false).await;

        let recorded = recorded.lock().expect("recorded").clone();
        assert_eq!(
            recorded.len(),
            1,
            "one plan.update, one return: {recorded:?}"
        );
        let returned = &recorded[0];
        // The tool wrote a plan; the revision is the record's, added after the return.
        assert!(
            returned["details"]["plan"].get("revision").is_none()
                && returned["details"]["plan"].get("planRevision").is_none(),
            "the tool's snapshot stays what the tool wrote: {returned}"
        );
        assert!(
            returned["details"].get("planRevision").is_none(),
            "no revision is invented inside the tool's return: {returned}"
        );

        let seen = after.seen();
        assert_eq!(seen.len(), 1, "{seen:?}");
        assert_eq!(
            &seen[0].execution, returned,
            "AfterExecute is handed the tool's return unchanged"
        );

        let committed = observe.seen();
        assert_eq!(committed.len(), 1, "{committed:?}");
        let payload = &committed[0].payload;
        assert_eq!(
            committed[0].stored.as_ref(),
            Some(payload),
            "Observe reads the record it was told about"
        );
        let output_ref = payload["outputRef"]["digest"]
            .as_str()
            .unwrap_or_else(|| panic!("the plan result names its blob: {payload}"));
        assert_eq!(payload["outputDigest"], output_ref, "{payload}");
        let blob = fixture.store.get_blob(output_ref).expect("the plan blob");
        assert_eq!(
            output_ref,
            pet_kernel::canonical::sha256_digest(&blob),
            "the digest the record states is the final blob's own"
        );
        let snapshot: Value = serde_json::from_slice(&blob).expect("the snapshot parses");
        assert_eq!(snapshot["revision"], 1, "{snapshot}");
        assert_eq!(
            snapshot["planRevision"], payload["planRevision"],
            "the stored bytes and the record state the same revision"
        );
        assert_ne!(
            payload["outputDigest"], returned["outputDigest"],
            "the record names the rewritten blob, not the bytes the tool handed over"
        );
        let revisions: Vec<Value> = fixture
            .events()
            .into_iter()
            .filter(|(category, _)| *category == Category::PlanRevision)
            .map(|(_, payload)| payload)
            .collect();
        assert_eq!(revisions.len(), 1, "{revisions:?}");
        assert_eq!(
            revisions[0], payload["planRevision"],
            "the batch's revision event and the result name the same revision"
        );
        assert_eq!(committed[0].state, OperationState::Committed);
        assert_eq!(report.tool_executions, 1);
    }

    /// A block at `Observe` stops the callbacks that would follow — including the other
    /// point of a later call — while every result the group wrote stays, and the tail
    /// group is never dispatched.
    #[tokio::test]
    async fn a_block_at_observe_keeps_the_results_and_stops_the_work_that_would_follow() {
        let _lock = batch_lock().await;
        let fixture = fixture("observe-block");
        fixture.script(vec![
            calls_round(vec![
                probe_call(0, "probe.one"),
                probe_call(1, "probe.two"),
                probe_call(2, "probe.three"),
                write_draft(3, &fixture.workspace, "tail.txt"),
            ]),
            text("never asked"),
        ]);
        let gate = Arc::new(ExecutionGate::new(3));
        let facts = Arc::new(ProbeFacts::with_gate(Outcome::Succeeded, Arc::clone(&gate)));
        let tools = registry_of(
            &fixture.workspace,
            vec![
                Arc::new(ProbeTool {
                    name: "probe.one",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.two",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.three",
                    facts: Arc::clone(&facts),
                }),
            ],
        );
        let trace: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        fixture
            .registry
            .register(
                "session:s1",
                Arc::new(TraceHook {
                    id: "trace",
                    trace: Arc::clone(&trace),
                }),
            )
            .expect("registration");
        let blocking = ObserveProbe::new("observe", fixture.store.clone(), |index| {
            if index == 1 {
                Ok(HookDecision::Block {
                    reason: "stop after the second committed result".to_string(),
                })
            } else {
                Ok(HookDecision::Allow)
            }
        });
        fixture
            .registry
            .register("session:s1", blocking.clone())
            .expect("registration");
        let runner = fixture.runner_with_tools(tools, Arc::new(ProcessVerifier::new()), |config| {
            config.parallel_read_only = true
        });
        let request = fixture.request("read three then write");
        let control = fixture.control();

        let (report, ()) = tokio::join!(
            runner.run_turn(request, control),
            release_in_reverse_order(&gate)
        );
        let report = report.expect("the turn runs");

        let trace = trace.lock().expect("trace").clone();
        assert_eq!(trace.len(), 4, "A1 O1 A2 O2, then the block: {trace:?}");
        assert!(trace[0].starts_with("after:"), "{trace:?}");
        assert!(trace[1].starts_with("observe:"), "{trace:?}");
        assert!(trace[2].starts_with("after:"), "{trace:?}");
        assert!(trace[3].starts_with("observe:"), "{trace:?}");
        let results = fixture.tool_results();
        assert_eq!(
            results
                .iter()
                .filter(|result| result["outcome"] == "succeeded")
                .count(),
            3,
            "every result the group wrote stays: {results:?}"
        );
        let tail = results
            .iter()
            .find(|result| result["outcome"] == "not_started")
            .unwrap_or_else(|| panic!("the tail write has a synthetic record: {results:?}"));
        assert_eq!(tail["pairState"], "unpaired_synthetic");
        assert!(
            !fixture.workspace.join("tail.txt").exists(),
            "the tail group never ran"
        );
        assert!(
            !trace
                .iter()
                .any(|entry| entry.contains(&tail["operationId"].to_string())),
            "the synthetic tail result is not an execution and is not reported"
        );
        assert_eq!(report.terminal_state, TerminalState::Failed);
        assert_eq!(report.reason_codes[0].code, "tool_policy_denied");
        assert!(
            report.reason_codes[0]
                .detail
                .as_deref()
                .is_some_and(|detail| detail.contains("observe")),
            "{:?}",
            report.reason_codes[0]
        );
        assert!(fixture.audits("hook.failed").is_empty());
    }

    /// A cancel raised inside the `Observe` poll skips the callbacks after it; the group's
    /// results and ledger facts were committed first, and the cancel resolution says so.
    #[tokio::test]
    async fn a_cancel_during_observe_skips_the_callbacks_that_have_not_run() {
        let _lock = batch_lock().await;
        let fixture = fixture("observe-cancel");
        fixture.script(vec![
            calls_round(vec![
                probe_call(0, "probe.one"),
                probe_call(1, "probe.two"),
                probe_call(2, "probe.three"),
            ]),
            text("never asked"),
        ]);
        let gate = Arc::new(ExecutionGate::new(3));
        let facts = Arc::new(ProbeFacts::with_gate(Outcome::Succeeded, Arc::clone(&gate)));
        let tools = registry_of(
            &fixture.workspace,
            vec![
                Arc::new(ProbeTool {
                    name: "probe.one",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.two",
                    facts: Arc::clone(&facts),
                }),
                Arc::new(ProbeTool {
                    name: "probe.three",
                    facts: Arc::clone(&facts),
                }),
            ],
        );
        let trace: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        fixture
            .registry
            .register(
                "session:s1",
                Arc::new(TraceHook {
                    id: "trace",
                    trace: Arc::clone(&trace),
                }),
            )
            .expect("registration");
        let cancel = fixture.cancel.clone();
        let cancelling = ObserveProbe::new("observe", fixture.store.clone(), move |index| {
            if index == 0 {
                cancel.cancel("user_cancelled", "2026-12-14T00:00:00.000Z");
            }
            Ok(HookDecision::Allow)
        });
        fixture
            .registry
            .register("session:s1", cancelling.clone())
            .expect("registration");
        let runner = fixture.runner_with_tools(tools, Arc::new(ProcessVerifier::new()), |config| {
            config.parallel_read_only = true
        });
        let request = fixture.request("read three");
        let control = fixture.control();

        let (report, ()) = tokio::join!(
            runner.run_turn(request, control),
            release_in_reverse_order(&gate)
        );
        let report = report.expect("the turn runs");

        let trace = trace.lock().expect("trace").clone();
        assert_eq!(
            trace.len(),
            2,
            "A1 and O1 ran; the stop skips everything after: {trace:?}"
        );
        assert!(trace[0].starts_with("after:"), "{trace:?}");
        assert!(trace[1].starts_with("observe:"), "{trace:?}");
        assert_eq!(cancelling.seen().len(), 1);
        assert_eq!(fixture.tool_results().len(), 3);
        assert_eq!(report.terminal_state, TerminalState::Cancelled);
        let resolution = report
            .cancel_resolution
            .as_ref()
            .unwrap_or_else(|| panic!("a cancelled turn carries its resolution"));
        let resolutions = resolution["toolResolutions"]
            .as_array()
            .unwrap_or_else(|| panic!("the resolution names each operation: {resolution}"));
        assert_eq!(resolutions.len(), 3, "{resolution}");
        assert!(
            resolutions
                .iter()
                .all(|row| row["toolState"] == "committed_before_cancel"),
            "every result was committed before the stop reached the point: {resolution}"
        );
        assert!(fixture.audits("hook.failed").is_empty());
    }
}

struct ScriptedExec {
    inner: pet_tools::ExecRun,
    executions: Mutex<VecDeque<ToolExecution>>,
}

impl Tool for ScriptedExec {
    fn descriptor(&self) -> ToolDescriptor {
        self.inner.descriptor()
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        self.inner.prepare(arguments, ctx)
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        self.inner.recheck(prepared, ctx)
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        _ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            self.executions
                .lock()
                .expect("exec script")
                .pop_front()
                .expect("one execution per requested command")
        })
    }
}

fn exec_timeout() -> ToolExecution {
    ToolExecution {
        outcome: Outcome::CancelledQuiescent,
        summary: "timeout: the supervised process stopped".to_string(),
        output: Some(br#"{"interrupted":"timeout"}"#.to_vec()),
        output_digest: None,
        exit_code: Some(1),
        error_class: Some(ErrorClass::Timeout),
        truncated: false,
        execution_quiescent: true,
        side_effect_started: true,
        details: None,
    }
}

fn exec_retry_round(args: Vec<&str>, timeout_ms: u64) -> ProviderOutcome {
    let mut outcome = exec_round(if cfg!(windows) { "cmd" } else { "sh" }, args);
    outcome.tool_calls[0].arguments["timeoutMs"] = serde_json::json!(timeout_ms);
    outcome
}

async fn run_exec_retry(
    label: &str,
    second_args: Option<Vec<&str>>,
    executions: Vec<ToolExecution>,
) -> (Fixture, TurnReport) {
    let fixture = fixture(label);
    let first = exec_retry_round(vec!["-u", "test/verify.py"], 360_000);
    let mut turns = vec![first];
    if let Some(args) = second_args {
        turns.push(exec_retry_round(args, 480_000));
    }
    turns.push(text("the later verification result is delivered"));
    fixture.script(turns);
    let mut tools = pet_tools::registry(&fixture.workspace);
    tools.register(Arc::new(ScriptedExec {
        inner: pet_tools::ExecRun,
        executions: Mutex::new(executions.into()),
    }));
    let report = fixture
        .runner_with_tools(tools, Arc::new(ProcessVerifier::new()), |_config| {})
        .run_turn(fixture.request("verify the result"), fixture.control())
        .await
        .expect("the turn runs");
    (fixture, report)
}

#[tokio::test]
async fn a_later_success_of_the_same_exec_command_reconciles_its_timeout() {
    let (fixture, report) = run_exec_retry(
        "same-command-retry",
        Some(vec!["-u", "test/verify.py"]),
        vec![
            exec_timeout(),
            ToolExecution::succeeded("verification passed", b"PASS".to_vec()),
        ],
    )
    .await;
    assert_eq!(report.answer, "the later verification result is delivered");
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "the successful run of the same command supplies the missing observation: {:?}",
        report.reason_codes
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 2, "{results:?}");
    assert_eq!(results[0]["outcome"], "cancelled_quiescent");
    assert_eq!(results[1]["outcome"], "succeeded");
}

#[tokio::test]
async fn a_different_exec_command_does_not_hide_an_unresolved_timeout() {
    let (_fixture, report) = run_exec_retry(
        "different-command-retry",
        Some(vec!["-u", "test/other.py"]),
        vec![
            exec_timeout(),
            ToolExecution::succeeded("another command passed", b"PASS".to_vec()),
        ],
    )
    .await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(
        report.reason_codes[0]
            .detail
            .as_deref()
            .is_some_and(|detail| detail.contains("cancelled_quiescent")),
        "{:?}",
        report.reason_codes
    );
}

#[tokio::test]
async fn an_exec_timeout_without_a_retry_still_blocks_delivery() {
    let (_fixture, report) =
        run_exec_retry("unresolved-exec-timeout", None, vec![exec_timeout()]).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "verification_inconclusive");
}

#[tokio::test]
async fn an_earlier_exec_success_does_not_reconcile_a_later_timeout() {
    let (_fixture, report) = run_exec_retry(
        "success-before-timeout",
        Some(vec!["-u", "test/verify.py"]),
        vec![
            ToolExecution::succeeded("the first run passed", b"PASS".to_vec()),
            exec_timeout(),
        ],
    )
    .await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(
        report.reason_codes[0]
            .detail
            .as_deref()
            .is_some_and(|detail| detail.contains("cancelled_quiescent")),
        "{:?}",
        report.reason_codes
    );
}

#[tokio::test]
async fn a_failed_exec_retry_does_not_reconcile_the_timeout() {
    let (_fixture, report) = run_exec_retry(
        "failed-command-retry",
        Some(vec!["-u", "test/verify.py"]),
        vec![
            exec_timeout(),
            ToolExecution {
                outcome: Outcome::Failed,
                summary: "verification failed".to_string(),
                output: Some(b"FAIL".to_vec()),
                output_digest: None,
                exit_code: Some(1),
                error_class: Some(ErrorClass::ExternalError),
                truncated: false,
                execution_quiescent: true,
                side_effect_started: true,
                details: None,
            },
        ],
    )
    .await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(
        report.reason_codes[0]
            .detail
            .as_deref()
            .is_some_and(|detail| detail.contains("cancelled_quiescent")),
        "{:?}",
        report.reason_codes
    );
}

#[tokio::test]
async fn a_real_exec_timeout_followed_by_a_real_success_is_delivered() {
    let fixture = fixture("real-exec-retry");
    let args = if cfg!(windows) {
        vec!["/c", "ping -n 2 127.0.0.1"]
    } else {
        vec!["-c", "sleep 1"]
    };
    fixture.script(vec![
        exec_retry_round(args.clone(), 50),
        exec_retry_round(args, 10_000),
        text("the real retry passed"),
    ]);
    let report = fixture.run("run the real verification", |_config| {}).await;
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    let results = fixture.tool_results();
    assert_eq!(results.len(), 2, "{results:?}");
    assert_eq!(results[0]["outcome"], "cancelled_quiescent");
    assert_eq!(results[0]["errorClass"], "timeout");
    assert_eq!(results[1]["outcome"], "succeeded");
}

fn tool_result_payloads(fixture: &Fixture) -> Vec<Value> {
    fixture
        .events()
        .into_iter()
        .filter(|(category, _)| *category == Category::ToolResult)
        .map(|(_, payload)| payload)
        .collect()
}

fn tool_call_count(fixture: &Fixture) -> usize {
    fixture
        .events()
        .into_iter()
        .filter(|(category, _)| *category == Category::ToolCall)
        .count()
}

/// A call refused at `prepare` (invalid input) keeps its tool name and safe target in
/// the `unpaired_synthetic` result, and still writes no `tool_call` record or effect
/// class.
#[tokio::test]
async fn a_rejected_invalid_call_keeps_its_tool_identity_without_forging_a_tool_call() {
    let fixture = fixture("rejected-invalid");
    fixture.script(vec![
        ProviderOutcome {
            finish_reason: FinishReason::ToolUse,
            usage: Usage::reported(10, 5),
            text: String::new(),
            reasoning: String::new(),
            tool_calls: vec![ToolCallDraft {
                call_index: 0,
                tool_name: "fs.write".to_string(),
                // Missing `content`: prepare rejects it before a `tool_call` exists.
                // A simple relative path is the only kind of target the record keeps.
                arguments: serde_json::json!({"path": "src/a.txt"}),
            }],
            attempts: 1,
        },
        text("recovered after the refused call"),
    ]);
    let report = fixture.run("write it", |_config| {}).await;
    assert_eq!(report.answer, "recovered after the refused call");
    assert_eq!(
        tool_call_count(&fixture),
        0,
        "an invalid call never becomes a tool_call record"
    );
    let results = tool_result_payloads(&fixture);
    assert_eq!(results.len(), 1, "{results:?}");
    let result = &results[0];
    assert_eq!(result["pairState"], "unpaired_synthetic");
    assert_eq!(result["outcome"], "not_started");
    assert_eq!(result["errorClass"], "invalid_input");
    assert_eq!(result["toolName"], "fs.write");
    assert_eq!(result["target"]["targetKind"], "file");
    assert_eq!(result["target"]["normalizedTarget"], "src/a.txt");
    assert!(
        result.get("effectClass").is_none(),
        "rule C5: no effectClass is forged for a synthetic result: {result}"
    );
}

#[tokio::test]
async fn a_rejected_exec_call_keeps_its_tool_name_and_program_target() {
    let fixture = fixture("rejected-exec");
    fixture.script(vec![
        ProviderOutcome {
            finish_reason: FinishReason::ToolUse,
            usage: Usage::reported(10, 5),
            text: String::new(),
            reasoning: String::new(),
            tool_calls: vec![ToolCallDraft {
                call_index: 0,
                tool_name: "exec.run".to_string(),
                // Missing `program`: prepare rejects before a `tool_call` exists.
                arguments: serde_json::json!({"args": []}),
            }],
            attempts: 1,
        },
        text("answered instead"),
    ]);
    let report = fixture.run("run it", |_config| {}).await;
    assert_eq!(report.answer, "answered instead");
    assert_eq!(tool_call_count(&fixture), 0);
    let results = tool_result_payloads(&fixture);
    assert_eq!(results.len(), 1, "{results:?}");
    let result = &results[0];
    assert_eq!(result["pairState"], "unpaired_synthetic");
    assert_eq!(result["outcome"], "not_started");
    assert_eq!(result["errorClass"], "invalid_input");
    assert_eq!(result["toolName"], "exec.run");
    assert!(
        result.get("target").is_none(),
        "no program argument was present, so no target is invented: {result}"
    );
}

/// A policy hook blocking the reply records every call as an unpaired synthetic result
/// that still names the tool and path, without leaking the arguments' content.
#[tokio::test]
async fn a_policy_blocked_call_keeps_its_tool_identity_without_leaking_content() {
    let fixture = fixture("rejected-policy");
    fixture.script(vec![ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.write".to_string(),
            arguments: serde_json::json!({
                "path": "src/blocked.txt",
                "content": "SECRET_CONTENT_MUST_NOT_LEAK",
            }),
        }],
        attempts: 1,
    }]);
    fixture
        .registry
        .register(
            "session:s1",
            hook(
                "refuse-write",
                HookPoint::ToolBatchStarting,
                |_context, _payload| {
                    Ok(HookDecision::Block {
                        reason: "writes are frozen".to_string(),
                    })
                },
            ),
        )
        .expect("registration");
    let report = fixture.run("write it", |_config| {}).await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "tool_policy_denied"),
        "{:?}",
        report.reason_codes
    );
    assert_eq!(tool_call_count(&fixture), 0);
    let results = tool_result_payloads(&fixture);
    assert_eq!(results.len(), 1, "{results:?}");
    let result = &results[0];
    assert_eq!(result["pairState"], "unpaired_synthetic");
    assert_eq!(result["outcome"], "not_started");
    assert_eq!(result["errorClass"], "permission_denied");
    assert_eq!(result["toolName"], "fs.write");
    assert_eq!(result["target"]["targetKind"], "file");
    assert_eq!(result["target"]["normalizedTarget"], "src/blocked.txt");
    assert!(
        !result.to_string().contains("SECRET_CONTENT_MUST_NOT_LEAK"),
        "the refused call's arguments must not be copied into the result: {result}"
    );
}

#[tokio::test]
async fn a_refused_schedule_call_does_not_copy_sensitive_arguments_into_a_target() {
    let fixture = fixture("rejected-schedule");
    fixture.script(vec![
        ProviderOutcome {
            finish_reason: FinishReason::ToolUse,
            usage: Usage::reported(10, 5),
            text: String::new(),
            reasoning: String::new(),
            tool_calls: vec![ToolCallDraft {
                call_index: 0,
                tool_name: "schedule.create".to_string(),
                arguments: serde_json::json!({
                    "path": "C:/secret/note.txt",
                    "content": "SECRET_SCHEDULE_BODY",
                    "token": "SECRET_TOKEN",
                }),
            }],
            attempts: 1,
        },
        text("cannot schedule"),
    ]);
    let report = fixture.run("schedule it", |_config| {}).await;
    assert_eq!(report.answer, "cannot schedule");
    assert_eq!(tool_call_count(&fixture), 0);
    let results = tool_result_payloads(&fixture);
    assert_eq!(results.len(), 1, "{results:?}");
    let result = &results[0];
    assert_eq!(result["pairState"], "unpaired_synthetic");
    assert_eq!(result["outcome"], "not_started");
    assert_eq!(result["toolName"], "schedule.create");
    assert!(
        result.get("target").is_none(),
        "schedule arguments are not projected into a target: {result}"
    );
    let text = result.to_string();
    assert!(!text.contains("SECRET_SCHEDULE_BODY"), "{text}");
    assert!(!text.contains("SECRET_TOKEN"), "{text}");
    assert!(!text.contains("C:/secret/note.txt"), "{text}");
}
