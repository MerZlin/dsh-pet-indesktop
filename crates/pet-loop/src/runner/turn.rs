use super::checkpoint::Checkpoint;
use super::context::NEXT_SHRINK_PERCENTS;
use super::finish::{FinalizationResult, VerificationFinish};
use super::fish_review::ReviewGate;
use super::model::{
    class_remedy, outcome_delivers_body, outcome_served, stage_prefix, ModelCall, RequestIntent,
};
use super::state::{restored_baseline, DisplayRevisions, ToolCatalog};
use super::tool_call::{FinishReceipt, OperationLedger, ResultSubscriptions, ToolStop};
use super::{
    ContextMemory, LivePolicy, MeasuredRound, PlanSource, RuntimeSnapshotSource, TurnRunner,
    TurnSession, TurnSnapshot,
};
use crate::brokers::{QuestionBroker, SteeringOrigin, UnavailableBroker};
use crate::hooks::{
    AfterExecuteView, HookContext, HookPayload, HookPoint, HookResultView, HookStop,
    HookSubscriptionSnapshot, HookVerdict, ObserveView,
};
use crate::snapshot::{EffectiveRuntimeSnapshot, RuntimeInputs};
use crate::suffix;
use crate::{
    bounded, LoopConfig, LoopError, TurnControl, TurnReport, TurnRequest, REASON_DETAIL_LIMIT,
};
use crate::{idle, progress, readout, verify};
use pet_kernel::event::{EventEnvelope, FinishReason, IntentKind, ReasonCode};
use pet_kernel::ports::ToolCallDraft;
use pet_kernel::ports::{
    CapabilityState, MemorySource, MemoryTurnScope, ModelLimits, Provider, ProviderErrorClass,
    ToolRegistry, Verifier,
};
use pet_kernel::time::now_rfc3339_millis;
use pet_permission::PolicyConfig;
use pet_store::Store;
use serde_json::json;
use std::sync::Arc;
use std::time::Duration;
use tokio::time::Instant;

/// How many remaining work requests trigger the one near-limit convergence note.
const NEAR_REQUEST_LIMIT_LAST_REQUESTS: u64 = 2;

type ProvisionalSteeringAdmission = (
    Vec<(String, SteeringOrigin)>,
    Vec<crate::recovery::ProvisionalSteering>,
);

/// What a delivery found when it asked whether a settled child result is still owed a place
/// in the answer.
enum AdoptionGate {
    /// Nothing is owed; the answer may be delivered.
    Clear,
    /// The turn was reopened so one round can fold the result into the answer.
    Reopened,
    /// No round can be spent, so the receipts are already named as pending.
    Deferred,
}

/// What the model rounds of a turn ended with.
enum RoundsOutcome {
    /// The model left the rounds with an answer. Only the verifier may call it done.
    Answered(String),
    CheckpointDone(String),
    /// The turn already ended: a cancel, a provider failure, or a budget terminal.
    Terminal(Box<TurnReport>),
}

/// Whether a model call delivered the pictures its request carried to a usable reply.
///
/// `ModelCall::Answered` only says the provider returned an outcome, not that the outcome
/// accepted the request: a content-filter refusal, an error finish or a cancellation can
/// arrive as an ordinary outcome and is handled as a failure below. Those outcomes, an
/// empty stop and a tool-use reply with no call delivered nothing usable, so their
/// pictures stay unsettled and a later request may carry them again. A length-truncated
/// reply still delivered the request and keeps its finalization recovery.
fn outcome_delivered_images(call: &ModelCall) -> bool {
    match call {
        ModelCall::Answered(outcome) => match outcome.finish_reason {
            FinishReason::Stop => !outcome.text.trim().is_empty(),
            FinishReason::ToolUse => !outcome.tool_calls.is_empty(),
            FinishReason::Length => true,
            FinishReason::Cancelled | FinishReason::ContentFilter | FinishReason::Error => false,
        },
        _ => false,
    }
}

/// The endpoint's count of the last request, scaled to a prompt this build sizes at
/// `prompt_tokens`.
///
/// The ratio of the two readings of one prompt is this conversation's real cost per
/// estimated token; applying it to the next prompt is the calibration, and rounding up
/// keeps it on the side that cannot read low. `estimated` is the last round's estimate of
/// the prompt it sent, so the two numbers describe the same bytes.
fn scaled_reading(measured: MeasuredRound, prompt_tokens: u64) -> u64 {
    measured
        .measured
        .saturating_mul(prompt_tokens)
        .div_ceil(measured.estimated.max(1))
}

/// What the model is told when the tool call it just made could not be read.
///
/// One bounded paragraph, and every sentence is a fact about *this* turn: nothing was
/// dispatched, the attempt is not in the conversation, the parser's own words are quoted,
/// and the remedy names tools this registry actually has (`fs.write`, then `exec.run` the
/// file). It says how many retries there are so the model cannot plan on another.
fn malformed_call_note(message: &str) -> String {
    bounded(
        &format!(
            "The tool call you just made could not be used: its `arguments` string is not \
             valid JSON, so the arguments could not be read at all. Nothing was dispatched, \
             and that attempt is not part of this conversation. What the parser said: {}. \
             Make the call again in a form that survives this: keep each argument short, and \
             if the payload is a program longer than a line or two, write it to a file with \
             fs.write and then run that file with exec.run instead of embedding the whole \
             program in one argument string. This turn allows at most two retries for \
             this failure.",
            bounded(message, 400)
        ),
        1_024,
    )
}

/// Lands the bytes an event is about to name, keeping the claim on them until it commits.
///
/// The claim travels in `held` and ends when the event that names the digest is durable: a
/// collection in that window would leave the record pointing at bytes nobody can read, and a
/// bare write would be a reference that was never protected at all. Bytes this set already
/// holds are answered from that claim — two handles on one digest are two owners of one
/// reference, so the second would outlive the event that justified it.
///
/// Replacing what a claim holds is the caller's business: `held.clear()` before landing bytes
/// that supersede the ones it names ends exactly that claim, which is what an output the
/// record no longer points at needs.
fn land_owned_blob(
    store: &Store,
    held: &mut Vec<pet_store::BlobPut>,
    bytes: &[u8],
) -> Result<pet_kernel::BlobRef, LoopError> {
    let digest = pet_kernel::canonical::sha256_digest(bytes);
    if let Some(put) = held.iter().find(|put| put.digest() == digest) {
        return Ok(put.reference().clone());
    }
    let put = store.put_blob_owned(bytes)?;
    let reference = put.reference().clone();
    held.push(put);
    Ok(reference)
}

impl TurnRunner {
    pub fn new(
        store: Store,
        provider: Arc<dyn Provider>,
        tools: ToolRegistry,
        policy: PolicyConfig,
        verifier: Arc<dyn Verifier>,
        config: LoopConfig,
    ) -> TurnRunner {
        TurnRunner {
            store,
            provider,
            tools,
            policy,
            verifier,
            artifact_verifier: Arc::new(verify::ArtifactVerifier::new()),
            request_limit: config.request_limit(),
            config,
            grants: std::sync::Mutex::new(pet_permission::SessionGrantLedger::new()),
            session_grant_ttl_ms: pet_permission::SESSION_GRANT_TTL_MS,
            snapshot_source: None,
            live_policy: None,
            plan_source: None,
            questions: Arc::new(UnavailableBroker),
            memory: None,
            rewind: None,
            children: None,
            async_inputs: None,
            memory_persona: None,
            memory_workspace: None,
            context_memory: None,
            hooks: Arc::new(crate::hooks::HookRegistry::new()),
            request_observer: None,
            context_seed: None,
        }
    }

    pub fn with_seed_messages(mut self, messages: Vec<pet_kernel::ports::ChatMessage>) -> Self {
        self.context_seed = Some(pet_context::ContextSeed::new(messages));
        self
    }

    /// Installs an observer for every model request this runner sends.
    pub fn with_request_observer(
        mut self,
        observer: Arc<dyn crate::runner::RequestObserver>,
    ) -> TurnRunner {
        self.request_observer = Some(observer);
        self
    }

    /// Installs the runtime hook registry.
    ///
    /// Shared rather than per-turn: registration is keyed by session inside the registry, so
    /// the same registry serves every turn of a conversation and cannot act on another
    /// conversation's turn. An empty registry is what a runner already has, so this changes
    /// nothing until something is registered for the turn's session.
    pub fn with_hooks(mut self, hooks: Arc<crate::hooks::HookRegistry>) -> TurnRunner {
        self.hooks = hooks;
        self
    }

    /// The registry this runner consults, for a host that registers or unregisters between
    /// turns.
    pub fn hooks(&self) -> &Arc<crate::hooks::HookRegistry> {
        &self.hooks
    }

    /// Shares the process's context memory with this runner.
    ///
    /// Every runner a harness builds for a turn is handed the same one: a runner per turn is
    /// cheap, but a *memory* per turn would remember nothing.
    pub fn with_context_memory(mut self, memory: Arc<ContextMemory>) -> TurnRunner {
        self.context_memory = Some(memory);
        self
    }

    pub fn with_rewind(mut self, rewind: Arc<dyn pet_kernel::ports::RewindPort>) -> TurnRunner {
        self.rewind = Some(rewind);
        self
    }

    /// Puts the model's questions under `broker` — in production the transport bridge, in
    /// tests a script. Without it a question is answered `unavailable` immediately, which is
    /// what an unattended process must do.
    pub fn with_questions(mut self, broker: Arc<dyn QuestionBroker>) -> TurnRunner {
        self.questions = broker;
        self
    }

    /// Injects what the assistant remembers into each turn's system message.
    ///
    /// The source decides what is visible under which scope and renders each line with its
    /// origin and observation time; the loop only states the scope it may ask about and puts
    /// the section in a fixed position so the prompt prefix stays stable for the whole turn.
    pub fn with_memory_source(mut self, source: Arc<dyn MemorySource>) -> TurnRunner {
        self.memory = Some(source);
        self
    }

    /// The character slot this process runs for, when the host has one. It narrows the memory
    /// scope; it never widens it.
    pub fn with_memory_persona(mut self, persona: Option<String>) -> TurnRunner {
        self.memory_persona = persona.filter(|id| !id.trim().is_empty());
        self
    }

    /// The workspace id this process was launched for, used only when the turn's own
    /// snapshot names none.
    pub fn with_memory_workspace(mut self, workspace: Option<String>) -> TurnRunner {
        self.memory_workspace = workspace.filter(|id| !id.trim().is_empty());
        self
    }

    /// Folds finished child results into the parent turn's next request (§16.3 T2).
    ///
    /// The source answers per round, so a result that lands while the parent is still
    /// working is seen by the very next request instead of after the turn ends. What it
    /// returns is added to the **dynamic** part of the prompt and to the token reserve
    /// before the history is folded, so a large block makes the assembler fold history
    /// rather than silently overflow — and it never enters the stable prefix, which would
    /// invalidate the cache on every arrival.
    pub fn with_child_results(
        mut self,
        source: Arc<dyn pet_kernel::ports::ChildResultSource>,
    ) -> TurnRunner {
        self.children = Some(source);
        self
    }

    /// Wires real user steering to the unified async input source so a blocking `wait` can end
    /// on the input that actually arrived.
    pub fn with_async_inputs(
        mut self,
        source: Arc<dyn pet_kernel::ports::AsyncInputSource>,
    ) -> TurnRunner {
        self.async_inputs = Some(source);
        self
    }

    /// The scope a parent turn asks about its own children under.
    ///
    /// The identity is passed in rather than stored: a `TurnRunner` serves many turns, and
    /// the turn id is what makes this a *parent* scope — a child belongs to the turn that
    /// spawned it, so the next turn of the same session starts with an empty slate.
    /// Puts the turn's declarations and capability section under one snapshot, built by
    /// `source` (the harness answers it from the stored configuration).
    pub fn with_snapshot_source(mut self, source: Arc<dyn RuntimeSnapshotSource>) -> TurnRunner {
        self.snapshot_source = Some(source);
        self
    }

    /// Lets the dispatch read a live policy, so a narrowing save takes effect inside the
    /// turn that is already running instead of at the next launch.
    pub fn with_live_policy(mut self, source: Arc<dyn LivePolicy>) -> TurnRunner {
        self.live_policy = Some(source);
        self
    }

    /// Lets the host state **plan mode** per session (H0-W76).
    ///
    /// Without a source nobody is in plan mode, which is every deployment before this
    /// existed and every turn a host does not mark. With one, the answer is read once per
    /// turn and can only narrow the policy: writes and started processes are refused in
    /// layer A, so no mode, approval or plugin can lift it.
    pub fn with_plan_source(mut self, source: Arc<dyn PlanSource>) -> TurnRunner {
        self.plan_source = Some(source);
        self
    }

    /// The snapshot this turn runs under: the source's answer when one is wired, else the
    /// one the loop can build by itself.
    pub(super) fn snapshot_for_turn(
        &self,
        session_id: Option<&str>,
    ) -> Result<TurnSnapshot, LoopError> {
        if let Some(source) = &self.snapshot_source {
            match source.snapshot_for_turn(session_id, &self.tools) {
                Ok(snapshot) => {
                    return Ok(TurnSnapshot {
                        snapshot,
                        degraded: None,
                    });
                }
                // A settings document that cannot be read must not stop the assistant: an
                // unusable configuration file would otherwise refuse every turn. The turn
                // runs under the configuration this process was launched with, says so in a
                // `warning` diagnostic (W70: the sentence used to go into a per-turn list
                // nothing read), and the digest in its request records is not the panel's
                // — which is the truthful answer to "were these the same snapshot?".
                Err(reason) => {
                    let snapshot = self.assemble_launch_snapshot(session_id)?;
                    return Ok(TurnSnapshot {
                        snapshot,
                        degraded: Some(format!(
                            "the stored configuration could not be turned into a snapshot \
                             ({reason}), so this turn runs under the configuration the process \
                             was launched with"
                        )),
                    });
                }
            }
        }
        Ok(TurnSnapshot {
            snapshot: self.assemble_launch_snapshot(session_id)?,
            degraded: None,
        })
    }

    /// The snapshot from what the loop holds by value: the launch policy, its own mode and
    /// the registry it will resolve names through.
    fn assemble_launch_snapshot(
        &self,
        session_id: Option<&str>,
    ) -> Result<EffectiveRuntimeSnapshot, LoopError> {
        // The launch policy narrowed by plan mode, from the same predicate the dispatch
        // reads: a plan turn is not offered the tools it would be refused.
        let narrowed = match session_id {
            Some(session) => self.policy_for_session(session),
            None => self.policy_now(),
        };
        EffectiveRuntimeSnapshot::assemble(RuntimeInputs::for_turn(
            session_id.map(str::to_string),
            &narrowed,
            &self.config,
            &self.tools,
        ))
        .map_err(|error| {
            LoopError::Internal(format!(
                "the turn's runtime snapshot could not be built, so what may be offered \
                 cannot be stated: {error}"
            ))
        })
    }

    /// Replaces the artifacts checker. Tests that run inside a test binary (rather than
    /// `pet-harness`) point it at the real executable.
    pub fn with_artifact_verifier(mut self, verifier: Arc<dyn Verifier>) -> TurnRunner {
        self.artifact_verifier = verifier;
        self
    }

    pub fn with_command_verifier(mut self, verifier: Arc<dyn Verifier>) -> TurnRunner {
        self.verifier = verifier;
        self
    }

    pub fn store(&self) -> &Store {
        &self.store
    }

    pub fn tools(&self) -> &ToolRegistry {
        &self.tools
    }

    pub fn request_limit(&self) -> Option<u64> {
        self.request_limit
    }

    pub fn with_provider(mut self, provider: Arc<dyn Provider>) -> Self {
        self.provider = provider;
        self
    }

    pub fn config(&self) -> &LoopConfig {
        &self.config
    }

    pub async fn run_user_tools(
        &self,
        request: TurnRequest,
        control: TurnControl,
        tools: Vec<Arc<dyn pet_kernel::ports::Tool>>,
        calls: Vec<ToolCallDraft>,
    ) -> Result<(), LoopError> {
        self.run_user_tools_with_commit(request, control, tools, calls, None)
            .await
    }

    pub async fn run_user_tools_with_commit(
        &self,
        request: TurnRequest,
        control: TurnControl,
        tools: Vec<Arc<dyn pet_kernel::ports::Tool>>,
        calls: Vec<ToolCallDraft>,
        commit: Option<&crate::TerminalCommit>,
    ) -> Result<(), LoopError> {
        let mut registry = self.tools.clone();
        for tool in tools {
            registry.register(tool);
        }
        let mut runner = TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            registry,
            self.policy_for_session(&request.identity.session_id),
            self.verifier.clone(),
            self.config.clone(),
        );
        runner.live_policy = self.live_policy.clone();
        runner.plan_source = self.plan_source.clone();
        runner.questions = self.questions.clone();
        runner.request_observer = self.request_observer.clone();
        let snapshot = runner.snapshot_for_turn(Some(&request.identity.session_id))?;
        let durable = runner
            .store
            .latest_context_projection(&request.identity.session_id, &request.identity.branch_id)?;
        let mut session = TurnSession::new(&runner, request, control, snapshot.snapshot, durable);
        session.terminal_commit = commit;
        session.store().record_turn_start(
            &session.identity,
            &session.turn_id,
            Some(&session.request.submission_id),
        )?;
        session.admit_user_intent(None).await?;
        let result = async {
            runner.provider.model_limits().ok_or_else(|| {
                LoopError::Internal("restore requires declared model limits".into())
            })?;
            for (index, call) in calls.iter().enumerate() {
                if session.cancelled() {
                    // Calls the turn never reached remain explicit cancelled facts.
                    session.record_cancelled_calls(&calls[index..]).await?;
                    break;
                }
                match session.run_tool_call(call).await? {
                    ToolStop::Continue => {}
                    ToolStop::Cancelled => {
                        // The call that was stopped is already settled by the pipeline; only
                        // the ones this loop has not reached need a record of their own.
                        session.record_cancelled_calls(&calls[index + 1..]).await?;
                        break;
                    }
                    ToolStop::OutOfTime => {
                        // The turn's clock, not a hook fault: the calls this loop has not
                        // reached are recorded as never started, and the turn ends with the
                        // budget terminal.
                        session.record_timed_out_calls(&calls[index + 1..]).await?;
                        session.hook_wall_clock_terminal().await?;
                        return Ok(());
                    }
                    ToolStop::Blocked {
                        point,
                        hook_id,
                        reason,
                    } => {
                        // Unreachable as this runner is built today (it carries no registry),
                        // but a stop must end the turn rather than be dropped on the floor.
                        session
                            .record_blocked_calls(&calls[index + 1..], point, &hook_id, &reason)
                            .await?;
                        session
                            .hook_block_terminal(point, &hook_id, &reason)
                            .await?;
                        return Ok(());
                    }
                }
            }
            session
                .finish_delivered_unverified(
                    "User-requested file restore operations settled; see the per-file results.",
                )
                .await?;
            Ok(())
        }
        .await;
        if let Err(error) = &result {
            session.settle_failed(error).await;
        }
        result
    }

    pub async fn run_turn(
        &self,
        request: TurnRequest,
        control: TurnControl,
    ) -> Result<TurnReport, LoopError> {
        self.run_turn_with_original(request, control, None).await
    }

    pub async fn run_turn_with_original(
        &self,
        request: TurnRequest,
        control: TurnControl,
        original_user_text: Option<&str>,
    ) -> Result<TurnReport, LoopError> {
        self.run_turn_with_source(request, control, original_user_text, None)
            .await
    }

    pub async fn run_turn_with_source(
        &self,
        request: TurnRequest,
        control: TurnControl,
        original_user_text: Option<&str>,
        application_source: Option<(serde_json::Value, String)>,
    ) -> Result<TurnReport, LoopError> {
        self.run_turn_with_commit(
            request,
            control,
            original_user_text,
            application_source,
            None,
        )
        .await
    }

    pub async fn run_turn_with_commit(
        &self,
        request: TurnRequest,
        control: TurnControl,
        original_user_text: Option<&str>,
        application_source: Option<(serde_json::Value, String)>,
        commit: Option<&crate::TerminalCommit>,
    ) -> Result<TurnReport, LoopError> {
        let turn_id =
            request.identity.turn_id.clone().ok_or_else(|| {
                LoopError::Internal("the turn identity needs a turnId".to_string())
            })?;
        // The snapshot is taken before anything is written or asked. From this point the
        // turn's declarations, its capability section and its audit digest are one object,
        // and a configuration saved later in the turn cannot change what it was told — a
        // save that widens takes effect next turn, which is what the caller was promised.
        let turn_snapshot = self.snapshot_for_turn(Some(&request.identity.session_id))?;
        let durable = self
            .store
            .latest_context_projection(&request.identity.session_id, &request.identity.branch_id)?;
        let mut session = TurnSession::new(self, request, control, turn_snapshot.snapshot, durable);
        session.application_source = application_source;
        session.terminal_commit = commit;
        if let Some(reason) = turn_snapshot.degraded {
            // A settings document that could not be read is a thing the person who saved
            // it has to hear: their change is not in force, and the turn is running under
            // the configuration this process was launched with.
            session
                .control
                .display
                .diagnostic(&session.identity, "warning", &reason);
        }
        match super::plan_history::current_plan_from_history(session.store(), &session.identity) {
            Ok((plan, revision)) => session.fish_review.note_plan(&plan, revision),
            Err(error) => session.control.display.diagnostic(
                &session.identity,
                "warning",
                &format!("Plan delivery checks could not be read: {error}"),
            ),
        }
        match super::file_observation::recover_once(
            session.store(),
            &session.identity,
            std::path::Path::new(&session.snapshot.workspace_root),
        ) {
            Ok(_) => {}
            Err(error) => session.control.display.diagnostic(
                &session.identity,
                "warning",
                &format!("File read observations could not be recovered from history: {error}"),
            ),
        }
        session.record_memory_injection();
        // Everything from here on is inside one settlement boundary, including the steps
        // before the drive loop: `admit_user_intent` writes the intent's content blob,
        // and a store failure there used to return before any terminal was written —
        // the turn then sat with `terminal_state = NULL` forever.
        let started = session.store().record_turn_start(
            &session.identity.clone(),
            &turn_id,
            Some(&session.request.submission_id),
        );
        let outcome = match started {
            Ok(()) => match session.admit_user_intent(original_user_text).await {
                Ok(event) => {
                    session.user_intent = Some(event);
                    session.drive().await
                }
                Err(error) => Err(error),
            },
            Err(error) => return Err(error.into()),
        };
        match outcome {
            Ok(report) => Ok(report),
            Err(error) => {
                // A step that fails inside the turn must not leave the turn open: an
                // unterminated turn is indistinguishable from a hang for the client,
                // and the next start would settle it by recovery with no record of
                // why. The reason code carries the failure, and the error is still
                // returned so the caller cannot mistake this for a normal end.
                session.settle_failed(&error).await;
                Err(error)
            }
        }
    }
}

impl<'a> TurnSession<'a> {
    pub(super) fn new(
        runner: &'a TurnRunner,
        request: TurnRequest,
        control: TurnControl,
        snapshot: EffectiveRuntimeSnapshot,
        durable: Option<pet_store::cache_epoch::StoredProjection>,
    ) -> TurnSession<'a> {
        Self::new_inner(runner, request, control, snapshot, durable, false)
    }

    /// A turn-shaped session that only performs one manual compaction.
    ///
    /// It is constructed directly, never through submission acceptance: no turn row,
    /// user intent, model message or terminal is written. The identity carries the
    /// compaction operation instead of a turn, and `build_context` records its cut with
    /// `reason: manual`.
    pub(super) fn for_compaction(
        runner: &'a TurnRunner,
        identity: pet_kernel::Identity,
        cancel: pet_kernel::CancelToken,
        display: Arc<dyn crate::DisplaySink>,
        snapshot: EffectiveRuntimeSnapshot,
        durable: Option<pet_store::cache_epoch::StoredProjection>,
    ) -> TurnSession<'a> {
        let operation_suffix = identity
            .operation_id
            .as_deref()
            .map(suffix)
            .unwrap_or("compact")
            .to_string();
        let submission_id = format!("submission:{operation_suffix}");
        let payload_digest = pet_kernel::canonical::sha256_digest(submission_id.as_bytes());
        let receipt = pet_kernel::ports::AcceptanceReceipt {
            receipt_id: pet_store::derive_receipt_id(&pet_kernel::DedupKey::from_identity(
                &identity,
                &submission_id,
            )),
            accepted_sequence: 1,
            accepted_at: pet_kernel::time::now_rfc3339_millis(),
            payload_digest: payload_digest.clone(),
            status: "accepted".to_string(),
            result_ref: None,
            turn_id: None,
            delivery_status: None,
            plan_revision: None,
        };
        let request = TurnRequest {
            identity,
            submission_id,
            receipt,
            payload_digest,
            intent_kind: pet_kernel::event::IntentKind::UserMessage,
            source_kind: None,
            content: String::new(),
            host_system: None,
            verification: None,
            attachments: Vec::new(),
        };
        let control = TurnControl {
            cancel,
            display,
            approvals: Arc::new(crate::brokers::RefusingBroker),
            steering: Arc::new(crate::brokers::SharedSteering::new()),
        };
        let mut session = Self::new_inner(runner, request, control, snapshot, durable, true);
        session.force_fold_next = true;
        session
    }

    fn new_inner(
        runner: &'a TurnRunner,
        request: TurnRequest,
        control: TurnControl,
        snapshot: EffectiveRuntimeSnapshot,
        durable: Option<pet_store::cache_epoch::StoredProjection>,
        compaction_only: bool,
    ) -> TurnSession<'a> {
        let turn_id = request.identity.turn_id.clone().unwrap_or_default();
        let suffix_source = request
            .identity
            .turn_id
            .as_deref()
            .or(request.identity.operation_id.as_deref())
            .unwrap_or_default();
        let turn_suffix = suffix(suffix_source).to_string();
        let verification_id = format!("verification:{turn_suffix}");
        let identity = request.identity.clone();
        if let Some(source) = runner.async_inputs.as_ref() {
            let source_for_offer = Arc::clone(source);
            let identity_for_offer = identity.clone();
            let pending_generation =
                control
                    .steering
                    .observe_offers_with_generation(Arc::new(move |generation| {
                        source_for_offer.steering_arrived_at(&identity_for_offer, generation);
                    }));
            pet_kernel::failpoint::hit(crate::recovery::STEERING_AFTER_OBSERVER_REGISTRATION);
            if let Some(generation) = pending_generation {
                source.steering_arrived_at(&identity, generation);
            }
        }
        let declared_paths: Vec<String> = request
            .verification
            .as_ref()
            .map(|spec| {
                spec.expect_file
                    .iter()
                    .map(|path| pet_kernel::paths::display_path(path))
                    .chain(spec.artifacts.iter().map(|entry| entry.path.clone()))
                    .collect()
            })
            .unwrap_or_default();
        // The prefix guard's baseline: the last request this conversation made, when this
        // process still remembers it. Taken here because the literal below moves both the request
        // and the identity.
        // The baseline: this process's own memory of the conversation first, then — after a
        // restart, where memory cannot have it — the last projection the log recorded. Nothing
        // here treats an empty answer as "the prefix was fine": `BaselineSource::None` is carried
        // into every record this turn writes.
        let (baseline, baseline_kind) = match runner.recall_baseline(&request.identity.session_id) {
            Some(baseline) => (Some(baseline), pet_kernel::event::BaselineSource::Process),
            None => match durable.and_then(restored_baseline) {
                Some(baseline) => (Some(baseline), pet_kernel::event::BaselineSource::Durable),
                None => (None, pet_kernel::event::BaselineSource::None),
            },
        };
        // What the assistant remembers, read once, before anything is written or asked. The
        // scope is the turn's own identity plus the workspace the snapshot names — never a
        // name the model could supply — and a scope nobody named contributes nothing.
        let memory = runner.memory.as_ref().and_then(|source| {
            source.injection_for_turn(&MemoryTurnScope {
                profile_id: identity.profile_id.clone(),
                workspace_id: if snapshot.workspace_id.trim().is_empty() {
                    runner.memory_workspace.clone()
                } else {
                    Some(snapshot.workspace_id.clone())
                },
                persona_id: runner.memory_persona.clone(),
                session_id: identity.session_id.clone(),
            })
        });
        TurnSession {
            runner,
            request,
            application_source: None,
            user_intent: None,
            application_rejections: Default::default(),
            control,
            identity,
            snapshot,
            turn_id,
            pending_child_refs: Vec::new(),
            accepted_child_refs: Default::default(),
            children_pending: None,
            environment_line: None,
            environment_stale: true,
            hook_directive: None,
            turn_suffix,
            event_counter: 0,
            rounds: 0,
            model_calls: 0,
            display_revisions: DisplayRevisions::default(),
            last_request_id: None,
            tool_executions: 0,
            progress: progress::ProgressLedger::new(runner.config.progress.clone()),
            progress_warning_count: 0,
            pending_progress_warnings: Vec::new(),
            injected_notes: progress::InjectedNotes::default(),
            fish_review: super::fish_review::ReviewState::with_tracked_paths(declared_paths),
            fish_spawn_seen: false,
            fish_reminder_pending: false,
            fish_reminder_sent: false,
            checkpoint_steering_queued: false,
            checkpoint_recovery: None,
            checkpoint_route: None,
            checkpoint_note: None,
            last_progress_at: None,
            operation_seq: 0,
            tokens_measured: 0,
            tokens_estimated: 0,
            tokens_reserved: 0,
            request_usage: Vec::new(),
            events_written: 0,
            started: Instant::now(),
            started_at: now_rfc3339_millis(),
            approval_wait_ms: 0,
            finalization_attempts: 0,
            operations: OperationLedger::default(),
            side_effect_unknown: false,
            execution_quiescent: true,
            last_answer: String::new(),
            last_plan_revision: None,
            last_plan_block: None,
            goal_history: super::goal_history::GoalHistory::default(),
            live_records: super::live_records::LiveRecordCache::default(),
            answered_requests: 0,
            last_request_max_tokens: 0,
            pending_partial_assistant: None,
            last_round_pruned_tool_calls: 0,
            length_work_continuations: 0,
            length_thinking_off_used: false,
            verification_id,
            verification_attempts: 0,
            verification_follow_ups: 0,
            workspace_deliverable_written: false,
            verification_candidates: Vec::new(),
            verification_spec_prompt_attempted: false,
            verification_supplemented: false,
            verification_approval_asks: 0,
            empty_completions: 0,
            malformed_call_retries: 0,
            round_reasoning_suspended: false,
            stream_idle_retries: 0,
            wrap_up_attempted: false,
            near_request_limit_noted: false,
            last_verdict: None,
            follow_up_blocked: None,
            finalization_refs: Vec::new(),
            pending_delivery: None,
            pending_delivery_put: None,
            pending_cancel_resolution: None,
            terminal_commit: None,
            terminal_sealed: false,
            closing: None,
            verification_evidence_records: 0,
            turn_end_facts: None,
            provider_stop_unconfirmed: false,
            artifacts: Vec::new(),
            context: None,
            last_dispatched_round: None,
            baseline,
            baseline_kind,
            first_assembly: true,
            images: Vec::new(),
            read_media: Vec::new(),
            sent_attachment_sources: std::collections::HashSet::new(),
            sent_tool_media: std::collections::HashSet::new(),
            tool_images_projection: false,
            admitted_tool_media: std::collections::HashSet::new(),
            pending_sent_images: None,
            overflow_recoveries: 0,
            overflow_shrink_percent: 0,
            force_fold_next: false,
            compaction_only,
            compaction_cancelled: false,
            recorded_compaction: None,
            measured_round: None,
            reported_fold_decline: None,
            rejected_calls: Vec::new(),
            memory,
            asked_questions: std::collections::BTreeMap::new(),
            question_wait_ms: 0,
            tool_catalog: ToolCatalog::Full,
            failures: readout::FailureLedger::new(),
        }
    }

    async fn budget_check(&mut self) -> Result<Option<TurnReport>, LoopError> {
        let spent = self.spent_ceiling();
        self.finish_budget_check(spent).await
    }

    /// The budget check after a model reply, before any work from the reply is dispatched.
    ///
    /// Replicates the inline order token → request → wall clock. Token wins first. When the
    /// request ceiling is spent and the builtin step-ceiling hook is active, the next
    /// `StepStarting` is entered right here through the hook registry (see
    /// [`TurnSession::step_starting_at_request_ceiling`]) rather than after the reply's tool
    /// batch runs; without the builtin the inline request gate terminates directly. The wall
    /// clock is consulted only when the request ceiling was not reached, exactly as the
    /// inline reading orders its gates.
    async fn budget_check_after_reply(&mut self) -> Result<Option<TurnReport>, LoopError> {
        if let Some(report) = self.finish_budget_check(self.token_ceiling_spent()).await? {
            return Ok(Some(report));
        }
        if let Some(spent) = self.request_ceiling_spent() {
            if self.builtin_step_ceiling_active() {
                return self.step_starting_at_request_ceiling().await;
            }
            return self.finish_budget_check(Some(spent)).await;
        }
        self.finish_budget_check(self.wall_clock_spent()).await
    }

    async fn finish_budget_check(
        &mut self,
        spent: Option<(&'static str, String)>,
    ) -> Result<Option<TurnReport>, LoopError> {
        let Some((code, detail)) = spent else {
            return Ok(None);
        };
        let ceiling = self.runner.config.budget.token_ceiling();
        let report = self.budget_terminal(ceiling, code, detail).await?;
        Ok(Some(report))
    }

    /// Whether the builtin step-ceiling guard is installed for this turn's session at the
    /// point that can carry the deferred request ceiling.
    fn builtin_step_ceiling_active(&self) -> bool {
        self.runner
            .hooks
            .active_hooks(&self.identity.session_id, HookPoint::StepStarting)
            .iter()
            .any(|hook_id| hook_id == crate::hooks::BUILTIN_STEP_CEILING)
    }

    /// A narrowing warning with the whole request put back in front of the model: the
    /// original words and what the turn has spent so far. The plan items stay in their own
    /// live context block; this note only says to re-read them, so a warning never repeats
    /// model-written or tool-supplied text.
    fn reanchor_note(&self, message: &str) -> String {
        let goal = self
            .request
            .content
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        format!(
            "{message}\n[global re-anchor] Original request: \"{}\" — so far this turn: {} \
             model request(s), {} tool execution(s). Re-read the original request above and \
             the current plan in the live context, then re-check the whole deliverable against \
             that choice before going deeper into this one detail.",
            goal, self.model_calls, self.tool_executions,
        )
    }

    /// Writes the model-visible notes for the progress warnings the last round produced.
    ///
    /// They are flushed here, before the next model request, rather than inside the tool
    /// step: a note is a `user_intent` message, and writing it while the round's
    /// `tool_result` records are still being committed would put a plain user message
    /// between a tool call and its result on the wire.
    async fn flush_progress_warnings(&mut self) -> Result<(), LoopError> {
        let warnings = std::mem::take(&mut self.pending_progress_warnings);
        let mut batches: Vec<Vec<crate::progress::ProgressWarning>> = Vec::new();
        let mut cumulative_slots: std::collections::HashMap<(String, u64), usize> =
            std::collections::HashMap::new();
        for warning in warnings {
            if warning.kind == crate::progress::ProgressWarningKind::CumulativeRepeatedToolCall {
                let key = (
                    warning.tool_name.clone().unwrap_or_default(),
                    warning.threshold,
                );
                if let Some(&index) = cumulative_slots.get(&key) {
                    batches[index].push(warning);
                } else {
                    cumulative_slots.insert(key, batches.len());
                    batches.push(vec![warning]);
                }
            } else {
                batches.push(vec![warning]);
            }
        }
        let mut admitted: Vec<(String, Option<crate::progress::ProgressWarning>)> = Vec::new();
        for batch in batches {
            if batch[0].kind == crate::progress::ProgressWarningKind::CumulativeRepeatedToolCall {
                let mut fresh = false;
                for warning in &batch {
                    fresh |= self.injected_notes.admit(warning);
                }
                if fresh {
                    if let Some(message) = self.progress.cumulative_group_message(&batch[0]) {
                        admitted.push((message, None));
                    }
                }
                continue;
            }
            for warning in batch {
                if !self.injected_notes.admit(&warning) {
                    continue;
                }
                let message =
                    if warning.kind == crate::progress::ProgressWarningKind::AttentionNarrowing {
                        self.reanchor_note(&warning.message)
                    } else {
                        warning.message.clone()
                    };
                let checkpoint = if warning.high_risk {
                    Some(warning.clone())
                } else {
                    None
                };
                admitted.push((message, checkpoint));
            }
        }
        for (message, checkpoint) in admitted {
            let ordinal = self.progress_warning_count;
            self.progress_warning_count = self.progress_warning_count.saturating_add(1);
            self.write_note("progress-warning", ordinal, message)
                .await?;
            if let Some(warning) = checkpoint {
                if self.checkpoint_allowed() && self.control.steering.is_empty() {
                    self.progress.request_checkpoint(&warning);
                }
            }
        }
        if self.fish_reminder_pending {
            self.fish_reminder_pending = false;
            // A `task.spawn` later in the same reply already answered this reminder.
            if !self.fish_spawn_seen {
                let ordinal = self.progress_warning_count;
                self.progress_warning_count = self.progress_warning_count.saturating_add(1);
                self.write_note(
                    "progress-warning",
                    ordinal,
                    "Fish school is on. When there is an independent part that benefits from \
                     parallel work, you may use task.spawn to delegate a subtask with a clear \
                     brief and relevant file paths. Small or tightly coupled work can be done \
                     directly; delegation is optional."
                        .to_string(),
                )
                .await?;
            }
        }
        Ok(())
    }

    /// Writes the one near-limit note before the next work request when the request
    /// ceiling is close (`1..=NEAR_REQUEST_LIMIT_LAST_REQUESTS` requests remain).
    ///
    /// Called only from the work-round loop, after `budget_check` has passed, so a turn
    /// whose ceiling is already spent terminates before writing anything and never gets
    /// another work request. The wrap-up request does not pass through here. A unique
    /// marker plus the session flag keep the note to at most one per turn.
    async fn note_near_request_limit(&mut self) -> Result<(), LoopError> {
        if self.near_request_limit_noted {
            return Ok(());
        }
        let Some(limit) = self.runner.request_limit() else {
            return Ok(());
        };
        let remaining = limit.saturating_sub(self.model_calls);
        if remaining == 0 || remaining > NEAR_REQUEST_LIMIT_LAST_REQUESTS {
            return Ok(());
        }
        self.near_request_limit_noted = true;
        self.write_note(
            "near-request-limit",
            0,
            format!(
                "Only {remaining} of this turn's {limit} work requests remain. Prioritize \
                 wrapping up now: keep the work already completed, finish only the essential \
                 remaining change, and give your final answer instead of starting new \
                 exploration. After the work budget is spent the harness stops the turn and \
                 may ask one final tools-withheld request for the answer."
            ),
        )
        .await?;
        self.control.display.diagnostic(
            &self.identity,
            "progress",
            &format!(
                "{remaining} work request(s) remain of the turn's {limit} request budget; \
                 asking the model to converge"
            ),
        );
        Ok(())
    }

    // -- hooks -----------------------------------------------------------

    /// Runs one point's chain for this turn's session and turns the verdict into what the
    /// call site must do.
    ///
    /// The empty-registry case is answered before anything is built: a session nobody
    /// registered a hook for takes one lookup and gets its payload back, which is what keeps
    /// a hookless turn byte-for-byte the one this loop sent before the extension existed.
    /// The tool call pipeline asks the same question at its decision points (`tool_point` in
    /// `tool_call`), and the result points answer it once per dispatch group through
    /// [`TurnSession::result_point_subscriptions`]; both halves of the extension share one
    /// registry, one policy and one failure path.
    pub(super) async fn hook_point(
        &mut self,
        point: HookPoint,
        payload: HookPayload,
    ) -> Result<HookStop, LoopError> {
        let step = self.rounds;
        let remaining = self.wall_clock_remaining();
        self.hook_point_at_step(point, payload, step, remaining, false)
            .await
    }

    /// The same point chain with the step number the context states for this one call.
    ///
    /// Used for the next-step `StepStarting` asked before a ceiling reply is dispatched: the
    /// logical step is `rounds + 1`, while `self.rounds` itself stays at the completed round
    /// so the budget terminal reports the same count the inline guard reports. With
    /// `immediate_when_spent`, a chain whose turn clock is already spent still polls each
    /// handler once without waiting, so a synchronous guard can decide while a waiting hook
    /// is cut off immediately.
    async fn hook_point_at_step(
        &mut self,
        point: HookPoint,
        payload: HookPayload,
        step: u64,
        remaining: Option<Duration>,
        immediate_when_spent: bool,
    ) -> Result<HookStop, LoopError> {
        let session_id = self.identity.session_id.clone();
        if self.runner.hooks.is_empty_for(&session_id, point) {
            return Ok(HookStop::Continue(payload));
        }
        let context = self.hook_context_at_step(point, step);
        let run = if immediate_when_spent {
            self.runner
                .hooks
                .run_with_immediate_decision(&context, payload, &self.control.cancel, remaining)
                .await
        } else {
            self.runner
                .hooks
                .run(&context, payload, &self.control.cancel, remaining)
                .await
        };
        Ok(self.consume_hook_run(run))
    }

    /// Gives the next `StepStarting` chain its decision before the ceiling reply's work is
    /// dispatched.
    ///
    /// The inline guard stops at the reply's budget check before any tool from that reply
    /// runs. For the builtin to decide the same ceiling without changing side effects, its
    /// `StepStarting` chain is entered here — through the registry, in hook order, with the
    /// logical next step — and the block is audited before the existing `budget_check`
    /// produces the inline budget terminal. A block ends the turn here, so the next loop
    /// never runs this point a second time; a custom hook ordered after the builtin does not
    /// run, and one ordered before it sees the same point once.
    ///
    /// The chain is bounded by the turn's remaining wall clock and cancel token. When that
    /// clock is already spent, handlers are polled once for an immediate answer: a waiting
    /// custom hook is cut off before the builtin runs (no builtin audit is invented), while
    /// a synchronous builtin still blocks. An `OutOfTime` here falls back to the full budget
    /// check, whose request gate precedes the wall-clock gate, so the terminal stays the
    /// request-priority budget terminal rather than a wall-clock terminal.
    async fn step_starting_at_request_ceiling(&mut self) -> Result<Option<TurnReport>, LoopError> {
        let next_step = self.rounds + 1;
        let remaining = self.wall_clock_remaining();
        match self
            .hook_point_at_step(
                HookPoint::StepStarting,
                HookPayload::default(),
                next_step,
                remaining,
                true,
            )
            .await?
        {
            HookStop::Continue(payload) => {
                if payload.directive.is_some() {
                    self.hook_directive = payload.directive;
                }
                // The builtin blocks while the ceiling is spent; if no hook refused the
                // point, keep the inline request gate instead of dispatching past it.
                self.budget_check().await
            }
            HookStop::Cancelled => Ok(Some(self.cancel_terminal().await?)),
            HookStop::OutOfTime => self.budget_check().await,
            HookStop::Blocked { hook_id, reason } => Ok(Some(
                self.step_starting_block_terminal(&hook_id, &reason).await?,
            )),
        }
    }

    /// Runs one result point's chain with its read-only view and the subscriptions its group
    /// froze.
    ///
    /// Who delivery may reach is the group's answer, not the registry's answer now: `snapshot`
    /// was taken before the group's first result was written, so it admits the registrations
    /// that existed then — a handler that registered while the group ran is not told about a
    /// result it had no part in and cannot block on it — while removal and pause are read
    /// again, so both take effect immediately. A group that began with nobody enters no
    /// handler at all.
    ///
    /// The same [`HookContext`], the same audit lane for faults, the same turn budget and the
    /// same verdict mapping as [`TurnSession::hook_point`]; only the entry into the registry
    /// differs (`run_result_scoped` hands the handler the result beside the empty patch
    /// surface). The chain's verdict is a decision about the work that would follow, never a
    /// second statement about the execution the view reports.
    pub(super) async fn hook_result_point(
        &mut self,
        point: HookPoint,
        view: &HookResultView<'_>,
        snapshot: &HookSubscriptionSnapshot,
    ) -> Result<HookStop, LoopError> {
        let context = self.hook_context(point);
        let run = self
            .runner
            .hooks
            .run_result_scoped(
                snapshot,
                &context,
                view,
                &self.control.cancel,
                self.wall_clock_remaining(),
            )
            .await;
        Ok(self.consume_hook_run(run))
    }

    /// Which registrations each result point of this dispatch group may reach, asked once
    /// before the group's first result is written.
    ///
    /// One answer serves both halves of the group's result decision. Before delivery it says
    /// whether keeping the execution value or the committed payload is worth anything; at
    /// delivery it names the registrations — the ones that existed when the group began — so a
    /// point with nobody keeps its half of the receipt out of the finish entirely (no view, no
    /// retained payload, no callback), and a hook that registers later starts with the next
    /// group instead of being handed a result it never saw.
    pub(super) fn result_point_subscriptions(&self) -> ResultSubscriptions {
        let session_id = &self.identity.session_id;
        ResultSubscriptions {
            after_execute: self
                .runner
                .hooks
                .subscriptions(session_id, HookPoint::AfterExecute),
            observe: self
                .runner
                .hooks
                .subscriptions(session_id, HookPoint::Observe),
        }
    }

    /// Tells the result points about one execution the finish already wrote down.
    ///
    /// The order is the order the points sit in one call's life: `AfterExecute` (the tool's
    /// return) then `Observe` (the committed record and its row state), for this call and then
    /// the next, in the order the model asked for. `None` means the turn carries on. `Some(stop)`
    /// is a decision about the work that would follow — the execution, its result record, the
    /// operation row and the files it changed stay exactly as they are, which is why nothing
    /// here closes an operation:
    ///
    /// * a block ends the turn the way any policy denial does, and the calls of this reply
    ///   that were never reached are recorded as such by the caller;
    /// * a cancel that was visible before or during a chain skips the callbacks that have not
    ///   run, including the other point of the same call;
    /// * a spent turn clock ends the turn with the budget terminal.
    ///
    /// Each half of the receipt exists only if its point had a subscriber when the group
    /// started, and the snapshot that decided so travels with it: delivery enters exactly the
    /// registrations the group began with, so a session with none never builds a view and a
    /// handler registered mid-group is not handed a result it did not see.
    pub(super) async fn deliver_finish_receipt(
        &mut self,
        receipt: FinishReceipt,
    ) -> Result<Option<ToolStop>, LoopError> {
        let FinishReceipt {
            after_execute,
            observe,
            subscriptions,
        } = receipt;
        if let Some(executed) = after_execute {
            if self.cancelled() {
                return Ok(Some(ToolStop::Cancelled));
            }
            let view = HookResultView::AfterExecute(AfterExecuteView {
                operation_id: &executed.operation_id,
                tool_name: &executed.tool_name,
                execution: &executed.execution,
            });
            if let Some(stop) = self
                .deliver_result_point(HookPoint::AfterExecute, &view, &subscriptions.after_execute)
                .await?
            {
                return Ok(Some(stop));
            }
        }
        if let Some(committed) = observe {
            if self.cancelled() {
                return Ok(Some(ToolStop::Cancelled));
            }
            let view = HookResultView::Observe(ObserveView {
                result: &committed.payload,
                state: committed.state,
            });
            if let Some(stop) = self
                .deliver_result_point(HookPoint::Observe, &view, &subscriptions.observe)
                .await?
            {
                return Ok(Some(stop));
            }
        }
        Ok(None)
    }

    /// Runs one result point's chain and maps its verdict to the dispatch's next step.
    ///
    /// A directive rides the next request exactly once, the same field a tool point's
    /// directive uses; a block names the point it happened at, so the record says which
    /// result a refusal came after.
    async fn deliver_result_point(
        &mut self,
        point: HookPoint,
        view: &HookResultView<'_>,
        snapshot: &HookSubscriptionSnapshot,
    ) -> Result<Option<ToolStop>, LoopError> {
        match self.hook_result_point(point, view, snapshot).await? {
            HookStop::Continue(payload) => {
                if payload.directive.is_some() {
                    self.hook_directive = payload.directive;
                }
                Ok(None)
            }
            HookStop::Blocked { hook_id, reason } => Ok(Some(ToolStop::Blocked {
                point,
                hook_id,
                reason,
            })),
            HookStop::Cancelled => Ok(Some(ToolStop::Cancelled)),
            HookStop::OutOfTime => Ok(Some(ToolStop::OutOfTime)),
        }
    }

    /// The facts one point's chain is told, from what this turn already holds.
    fn hook_context(&self, point: HookPoint) -> HookContext {
        self.hook_context_at_step(point, self.rounds)
    }

    fn hook_context_at_step(&self, point: HookPoint, step: u64) -> HookContext {
        HookContext {
            session_id: self.identity.session_id.clone(),
            turn_id: self.turn_id.clone(),
            point,
            step,
            model_calls: self.model_calls,
            request_limit: self.runner.request_limit(),
            verification_follow_ups: self.verification_follow_ups,
            verification_follow_up_limit: self.runner.config.verification_follow_up_limit,
            verification_declared: self.request.verification.is_some(),
        }
    }

    /// Writes the chain's faults and maps its verdict to what the call site must do.
    ///
    /// One mapping for the loop points and the result point: a cancel outranks a decision, a
    /// block names its hook, and a spent clock is the budget's fact rather than a fault.
    fn consume_hook_run(&mut self, run: crate::hooks::HookRun) -> HookStop {
        self.record_hook_failures(&run.failures);
        match run.verdict {
            HookVerdict::Continue => HookStop::Continue(run.payload),
            HookVerdict::Blocked { hook_id, reason } => HookStop::Blocked { hook_id, reason },
            HookVerdict::Cancelled => HookStop::Cancelled,
            HookVerdict::OutOfTime => HookStop::OutOfTime,
        }
    }

    /// Writes each fault where the closed event vocabulary cannot: the audit log, beside the
    /// memory injection record, and the notice lane for whoever is watching the turn.
    ///
    /// A failure here never propagates: the fault already happened, and losing its record
    /// must not become a second fault.
    fn record_hook_failures(&mut self, failures: &[crate::hooks::HookFailure]) {
        for failure in failures {
            let detail = failure.audit_detail(&self.identity.session_id, &self.turn_id);
            if self.store().audit("hook.failed", detail).is_err() {
                self.control.display.diagnostic(
                    &self.identity,
                    "warning",
                    "hook.failed: the hook fault could not be written to the audit log",
                );
                continue;
            }
            self.control.display.diagnostic(
                &self.identity,
                "hook.failed",
                &format!(
                    "{} at {}: {} (policy {})",
                    failure.hook_id,
                    failure.point.as_str(),
                    failure.fault.as_str(),
                    failure.on_failure.as_str()
                ),
            );
        }
    }

    /// Writes one hook block in the audit log: which hook refused which point and why.
    ///
    /// This is the durable fact that separates a builtin step-ceiling block from the inline
    /// guard's identical budget terminal: `hook.failed` only records faults, while a block
    /// that is answered by `budget_check` (the builtin at `StepStarting`) still happened at
    /// the hook point and must stay readable after the budget terminal is written.
    fn record_hook_block(&mut self, point: HookPoint, hook_id: &str, reason: &str) {
        let detail = json!({
            "hookId": hook_id,
            "point": point.as_str(),
            "reason": bounded(reason, REASON_DETAIL_LIMIT),
            "sessionId": self.identity.session_id,
            "turnId": self.turn_id,
        });
        if self.store().audit("hook.blocked", detail).is_err() {
            self.control.display.diagnostic(
                &self.identity,
                "warning",
                "hook.blocked: the hook block could not be written to the audit log",
            );
        }
    }

    /// Records a `StepStarting` block and closes the turn: the block audit first, then the
    /// budget check (a builtin step ceiling maps to the budget terminal it mirrors), and
    /// any other block to the policy-denial terminal.
    async fn step_starting_block_terminal(
        &mut self,
        hook_id: &str,
        reason: &str,
    ) -> Result<TurnReport, LoopError> {
        self.record_hook_block(HookPoint::StepStarting, hook_id, reason);
        if let Some(report) = self.budget_check().await? {
            return Ok(report);
        }
        self.hook_block_terminal(HookPoint::StepStarting, hook_id, reason)
            .await
    }

    /// Ends a turn because a hook refused a point.
    ///
    /// A block at `StepStarting` is answered by [`TurnSession::budget_check`] first at the
    /// call site: a builtin step ceiling that fires there closes the turn with the budget
    /// terminal it mirrors. Every other block is a policy denial, which is what a hook
    /// refusing to let the turn continue is.
    async fn hook_block_terminal(
        &mut self,
        point: HookPoint,
        hook_id: &str,
        reason: &str,
    ) -> Result<TurnReport, LoopError> {
        let detail = bounded(
            &format!(
                "a hook refused the turn at {}: {hook_id}: {reason}",
                point.as_str()
            ),
            REASON_DETAIL_LIMIT,
        );
        self.finish_failed(vec![ReasonCode::new("tool_policy_denied", Some(&detail))])
            .await
    }

    /// Ends a turn whose wall clock ran out while a hook was running.
    ///
    /// The budget's own terminal, not a hook failure: the chain stopped because the turn ran
    /// out of time, so `hook.failed` stays empty and no policy is applied. `budget_check`
    /// reads the same facts the ordinary budget stop reads (the clock is spent by
    /// construction); the fallback keeps the code if the clock lands a hair short of the
    /// check's boundary.
    async fn hook_wall_clock_terminal(&mut self) -> Result<TurnReport, LoopError> {
        if let Some(report) = self.budget_check().await? {
            return Ok(report);
        }
        let ceiling = self.runner.config.budget.token_ceiling();
        self.budget_terminal(
            ceiling,
            "budget_wall_clock",
            "the turn's wall clock ran out while a hook was running".to_string(),
        )
        .await
    }

    // -- the drive -------------------------------------------------------

    pub(super) fn invalidate_delivery_candidate(&mut self) {
        self.last_answer.clear();
    }

    fn reopen_for_rework(&mut self) {
        self.invalidate_delivery_candidate();
        self.control.steering.reopen();
    }

    /// Folds a settled child result into the answer before the answer is delivered.
    ///
    /// The closing wait reads the child source, and a source is a page assembled from the
    /// store: a generation published after that page was built is a settled result this answer
    /// never saw. The durable rows are the fact behind the page, so they are what this reads —
    /// the same rows the budget close reads, from one implementation.
    ///
    /// A result still unaccepted after it was given an adoption round is not offered a second
    /// one: the request budget is not a retry loop. It is named pending instead, and the
    /// delivery says so rather than handing over the old draft as complete.
    fn adopt_settled_results(
        &mut self,
        rounds: &mut std::collections::HashSet<String>,
    ) -> AdoptionGate {
        let receipts = match self.unshown_settled_results() {
            Ok(receipts) => receipts,
            Err(error) => {
                // An unreadable result ledger is "unknown", never "nothing owed".
                self.note_delivery_readiness(bounded(&error, 160));
                return AdoptionGate::Deferred;
            }
        };
        if receipts.is_empty() {
            return AdoptionGate::Clear;
        }
        let fresh: Vec<String> = receipts
            .iter()
            .filter(|receipt| !rounds.contains(*receipt))
            .cloned()
            .collect();
        if self.runner.children.is_some() && !fresh.is_empty() && self.spent_ceiling().is_none() {
            rounds.extend(fresh);
            return AdoptionGate::Reopened;
        }
        self.note_unshown_results(&receipts);
        AdoptionGate::Deferred
    }

    async fn drive(&mut self) -> Result<TurnReport, LoopError> {
        // Resolved once per turn: a turn that has no declared window is refused
        // before it writes anything, not in the middle of the first request.
        let limits = self.model_limits()?;
        // TurnStarting: the first loop-side point. A hook may hand the turn a directive or
        // refuse it before a single request is made; with nothing registered this is a map
        // lookup and the turn proceeds exactly as it did.
        match self
            .hook_point(HookPoint::TurnStarting, HookPayload::default())
            .await?
        {
            HookStop::Continue(payload) => {
                if payload.directive.is_some() {
                    self.hook_directive = payload.directive;
                }
            }
            HookStop::Cancelled => return self.cancel_terminal().await,
            // The turn's clock, not a hook fault: the budget ends the turn.
            HookStop::OutOfTime => return self.hook_wall_clock_terminal().await,
            HookStop::Blocked { hook_id, reason } => {
                return self
                    .hook_block_terminal(HookPoint::TurnStarting, &hook_id, &reason)
                    .await;
            }
        }
        // The submission's attachments become facts about files here, once, before any
        // request: the check is about the workspace, and repeating it per round would let a
        // file change under a turn whose own record says what it sent (D4.5-A9).
        self.load_images();
        // Receipts already given an adoption round, so a result the model's answer did not
        // fold in is named pending instead of buying adopter request after request.
        let mut adoption_rounds: std::collections::HashSet<String> =
            std::collections::HashSet::new();
        // At most one automatic model round caused by an uncommitted delivery merge per
        // turn, and never a second one for the same `planDigest`.
        let mut delivery_merge_reworked_digests: std::collections::HashSet<String> =
            std::collections::HashSet::new();
        'drive: loop {
            let (answer, checkpoint_checked) = match self.run_model_rounds(limits).await? {
                RoundsOutcome::Terminal(report) => return Ok(*report),
                RoundsOutcome::Answered(answer) => (answer, false),
                RoundsOutcome::CheckpointDone(answer) => (answer, true),
            };
            // T2: the model wants to close, but its own child may still be working. One
            // bounded wait, and only then the delivery — a result that lands inside the
            // wait is carried by the next round, so the answer the user reads already knows
            // about it. Nothing is added after a terminal: a late result is an audit fact
            // and a task row, never a second sentence in the same delivery (§16.3).
            let child_close = self.await_finished_children().await;
            self.children_pending = match &child_close {
                super::finish::ChildCloseOutcome::TimedOut { pending, .. } => Some(pending.clone()),
                _ => None,
            };
            if child_close.result_landed() {
                self.reopen_for_rework();
                continue;
            }
            let is_reviewer_child = self.identity.backend_id == "backend:child"
                && self.runner.config.role_id == "reviewer";
            if self.runner.config.turn_checkpoints && !is_reviewer_child {
                if self.cancelled() {
                    return self.cancel_terminal().await;
                }
                if !checkpoint_checked
                    && self.checkpoint_allowed()
                    && self.spent_ceiling().is_none()
                {
                    let recovery = self.checkpoint_recovery.take();
                    self.checkpoint_note = None;
                    let decision = self
                        .stop_checkpoint(limits, "the model proposed to stop")
                        .await?;
                    if self.cancelled() {
                        return self.cancel_terminal().await;
                    }
                    if !matches!(decision, Checkpoint::ParentBudgetExhausted(_)) {
                        if let Some(report) = self.budget_check().await? {
                            return Ok(report);
                        }
                    }
                    match decision {
                        Checkpoint::ParentBudgetExhausted(error) => {
                            let progress = self
                                .progress
                                .reading()
                                .triggered
                                .map(|code| (code, self.progress_detail()));
                            return self.finish_parent_budget_refusal(error, progress).await;
                        }
                        Checkpoint::Continue => {
                            self.checkpoint_recovery = recovery;
                            self.reopen_for_rework();
                            continue;
                        }
                        Checkpoint::Done(_) => {}
                        Checkpoint::Blocked(reason) | Checkpoint::InvalidAdjudication(reason) => {
                            if !self.control.steering.close_if_empty() {
                                self.checkpoint_recovery = recovery;
                                self.reopen_for_rework();
                                continue;
                            }
                            if let Some((code, _)) =
                                recovery.filter(|(_, before)| *before == self.progress.generation())
                            {
                                return self
                                    .budget_terminal(
                                        self.runner.config.budget.token_ceiling(),
                                        code,
                                        format!(
                                            "stuck repeating work after the checkpoint; {reason}"
                                        ),
                                    )
                                    .await;
                            }
                            // The gate could not decide, and that is all it says. The answer
                            // already exists and the user asked for it, so the turn falls
                            // through to the ordinary closing rules: a submission that
                            // declared no criterion ends `delivered_unverified` (W30-N07), and
                            // one that did is judged by its verifier. Reporting this as
                            // `failed · verification_inconclusive` would name a verification
                            // that never existed — the same conflation §2 removed for "no spec
                            // at all", reached through a different door.
                            self.checkpoint_note = Some(reason);
                        }
                    }
                }
                if !self.control.steering.close_if_empty() {
                    self.reopen_for_rework();
                    continue;
                }
            }
            // Leaving the rounds with an answer: only independent verification may
            // turn this into `completed`. A verdict that did not pass is not
            // necessarily the end of the turn — the model gets the verifier's own
            // finding and another chance at it, in the same turn.
            //
            // A settled child result this answer never saw comes first: delivering now would
            // hand over a draft the child's work is not in, and a write-capable result would
            // then have no answer that could merge it.
            match self.adopt_settled_results(&mut adoption_rounds) {
                AdoptionGate::Clear | AdoptionGate::Deferred => {}
                AdoptionGate::Reopened => {
                    self.reopen_for_rework();
                    continue;
                }
            }
            for name in self.runner.tools.names() {
                let Some(tool) = self.runner.tools.get(&name) else {
                    continue;
                };
                let proposal = match tool.before_delivery(&self.identity).await {
                    Ok(proposal) => proposal,
                    Err(error) => {
                        // The adoption gate above gave every durable unaccepted result its
                        // round; this refusal means the two reads disagreed. The receipt is
                        // named pending rather than the refusal being read as "nothing to
                        // merge".
                        if let Some(receipt) = pet_tools::tasks::adoption_refusal_receipt(&error) {
                            self.note_unshown_results(&[receipt]);
                            continue;
                        }
                        // The closing wait already reported these pending children and the
                        // delivery is already marked partial; keep that fact instead of
                        // pretending the pending merge check succeeded with nothing to merge.
                        if let Some(pending) = self.children_pending.as_mut() {
                            pending
                                .notes
                                .push(format!("delivery-time merge was not prepared: {error}"));
                            continue;
                        }
                        return self.finish_inconclusive(None, Some(&error), &answer).await;
                    }
                };
                if let Some(draft) = proposal {
                    let tool_name = draft.tool_name.clone();
                    let digest = draft
                        .arguments
                        .get("planDigest")
                        .and_then(|value| value.as_str())
                        .map(str::to_string);
                    let (stop, committed) = self.run_delivery_draft(&draft).await?;
                    match stop {
                        ToolStop::Continue => {}
                        ToolStop::Cancelled => return self.cancel_terminal().await,
                        ToolStop::OutOfTime => return self.hook_wall_clock_terminal().await,
                        ToolStop::Blocked {
                            point,
                            hook_id,
                            reason,
                        } => {
                            return self.hook_block_terminal(point, &hook_id, &reason).await;
                        }
                    }
                    // P1-13: the delivery-time operations are dispatches like any other, and
                    // they spend the same budget, so they report the same reading.
                    self.report_running_budget();
                    if self.cancelled() {
                        return self.cancel_terminal().await;
                    }
                    if !committed {
                        // The failed merge's own tool result is now in history: one bounded
                        // model round can read the conflict/candidates and resolve them. At a
                        // spent ceiling, after one such rework, or on a repeated digest, do not
                        // buy another round — close with real merge-pending facts instead.
                        let can_rework = !self.cancelled()
                            && self.spent_ceiling().is_none()
                            && delivery_merge_reworked_digests.is_empty()
                            && digest
                                .as_deref()
                                .is_some_and(|d| !delivery_merge_reworked_digests.contains(d));
                        if can_rework {
                            if let Some(digest) = digest {
                                delivery_merge_reworked_digests.insert(digest);
                            }
                            self.reopen_for_rework();
                            continue 'drive;
                        }
                        self.note_delivery_merge_not_committed(&tool_name);
                        break;
                    }
                }
            }
            if !answer.trim().is_empty() {
                match self.review_before_delivery(limits).await? {
                    ReviewGate::Proceed => {}
                    ReviewGate::Reopen => {
                        self.reopen_for_rework();
                        continue;
                    }
                    ReviewGate::ParentBudgetExhausted(error) => {
                        return self.finish_parent_budget_refusal(error, None).await;
                    }
                }
            }
            if let Some(report) = self.budget_check().await? {
                return Ok(report);
            }
            match self.verify_and_finish(&answer).await? {
                VerificationFinish::Terminal(report) => return Ok(*report),
                VerificationFinish::FollowUp => {
                    // The rejected draft remains in message history, not in the delivery slot.
                    self.reopen_for_rework();
                }
            }
        }
    }

    /// Whether the endpoint's own count of the previous request, scaled to this prompt,
    /// leaves no room for the answer this turn reserves.
    ///
    /// This is the estimate's calibration and not a second estimate: the last round's
    /// requested prompt is known twice — as this build charged it
    /// ([`MeasuredRound::estimated`]) and as the endpoint counted it
    /// ([`MeasuredRound::measured`]) — so their ratio is what this conversation's text
    /// really costs per estimated token, and applying it to the prompt about to be sent is
    /// the reading that cannot read low. Two readings are taken and the larger wins:
    ///
    /// * **scaled** — the whole prompt at the measured rate. Right when the tail grew by
    ///   text of the same kind, which is the common case (one more tool result);
    /// * **crediting** — last round's count plus this build's growth
    ///   ([`MeasuredRound::floor_for_window`]). Right when the new bytes are cheap: a fold
    ///   or a cheap layer that rewrote the tail must not be charged at the expensive rate.
    ///   A measured count at or over the declared window holds its floor at the window, so
    ///   an estimator-only shrink cannot bring it back under without a legal fold.
    ///
    /// A conversation the endpoint counted *below* the estimate is left alone — the ratio is
    /// clamped at one rather than used to widen the window — because an estimate that reads
    /// high costs a fold, and one that reads low costs a refused request.
    pub(super) fn anchor_says_over(
        &self,
        prompt_tokens: u64,
        limits: pet_kernel::ports::ModelLimits,
    ) -> bool {
        let reserved = self.context_budget(limits).reserved_output_tokens;
        let Some(measured) = self.measured_round else {
            return false;
        };
        let reading = scaled_reading(measured, prompt_tokens)
            .max(measured.floor_for_window(prompt_tokens, limits.context_window))
            .max(prompt_tokens);
        reading.saturating_add(reserved) > limits.context_window
    }

    /// The model rounds of this turn: from the first request to an answer text, or to
    /// whatever ends the turn earlier.
    ///
    /// Split out of [`TurnSession::drive`] so a verification follow-up can re-enter it
    /// without a second `drive`: the budget, the cancel checks and the context build
    /// are the same code on the first pass and on a pass driven by a failed verdict.
    async fn run_model_rounds(&mut self, limits: ModelLimits) -> Result<RoundsOutcome, LoopError> {
        // The prompt size the endpoint rejected, when the previous attempt was refused for
        // length. A recovery that produced the same size is not re-sent: asking the same
        // question twice is what a retry policy does, and this is not one (D4.5-A9).
        let mut rejected_prompt: Option<u64> = None;
        loop {
            self.rounds += 1;
            if self.cancelled() {
                return Ok(RoundsOutcome::Terminal(Box::new(
                    self.cancel_terminal().await?,
                )));
            }
            // StepStarting: before the round's steering is admitted, its budget checked or
            // its context assembled. A block that is really the step ceiling is answered by
            // `budget_check` first, so the terminal it produces is the budget's own.
            match self
                .hook_point(HookPoint::StepStarting, HookPayload::default())
                .await?
            {
                HookStop::Continue(payload) => {
                    if payload.directive.is_some() {
                        self.hook_directive = payload.directive;
                    }
                }
                HookStop::Cancelled => {
                    return Ok(RoundsOutcome::Terminal(Box::new(
                        self.cancel_terminal().await?,
                    )));
                }
                HookStop::OutOfTime => {
                    return Ok(RoundsOutcome::Terminal(Box::new(
                        self.hook_wall_clock_terminal().await?,
                    )));
                }
                HookStop::Blocked { hook_id, reason } => {
                    let report = self.step_starting_block_terminal(&hook_id, &reason).await?;
                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                }
            }
            let admitted_with_origins = self.admit_steering_with_origins(false)?;
            let _ = std::mem::take(&mut self.checkpoint_steering_queued);
            let real_user_admitted = admitted_with_origins
                .iter()
                .any(|(_, origin)| origin.is_user());
            if real_user_admitted {
                self.progress.note_user_input();
                // Warnings produced before the correction name pre-steering counts; dropping
                // them keeps the post-steering request and checkpoint state consistent.
                self.pending_progress_warnings.clear();
                self.injected_notes.restart();
                self.checkpoint_recovery = None;
            }
            if let Some(report) = self.budget_check().await? {
                return Ok(RoundsOutcome::Terminal(Box::new(report)));
            }
            self.flush_progress_warnings().await?;
            if self.checkpoint_allowed()
                && real_user_admitted
                && self.progress.reading().triggered.is_some()
            {
                self.progress.acknowledge();
                self.checkpoint_recovery = None;
            }
            // A high-risk warning (the last configured warning step, or a Focus's one-shot
            // convergence rung) can ask the stop checkpoint to make the model converge.
            // Earlier warnings are model-visible notes only.
            let warning_checkpoint = if self.progress.reading().triggered.is_none()
                && self.checkpoint_allowed()
                && self.control.steering.is_empty()
            {
                self.progress.take_checkpoint_request()
            } else {
                None
            };
            if self.progress.reading().triggered.is_none() {
                if let Some(detail) = warning_checkpoint {
                    if self.checkpoint_allowed() {
                        self.checkpoint_note = None;
                        match self.stop_checkpoint(limits, &detail).await? {
                            Checkpoint::ParentBudgetExhausted(error) => {
                                let progress = self
                                    .progress
                                    .checkpoint_reason()
                                    .map(|code| (code, detail.clone()));
                                let report =
                                    self.finish_parent_budget_refusal(error, progress).await?;
                                return Ok(RoundsOutcome::Terminal(Box::new(report)));
                            }
                            Checkpoint::Continue => {
                                if !self.checkpoint_steering_queued {
                                    self.progress.restore_checkpoint_request(detail);
                                }
                                self.checkpoint_recovery = None;
                                continue;
                            }
                            Checkpoint::Done(reason) => {
                                if let Some(report) = self.budget_check().await? {
                                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                                }
                                if !self.control.steering.close_if_empty() {
                                    continue;
                                }
                                self.last_answer = reason.clone();
                                return Ok(RoundsOutcome::CheckpointDone(reason));
                            }
                            Checkpoint::Blocked(reason)
                            | Checkpoint::InvalidAdjudication(reason) => {
                                self.checkpoint_note = Some(reason);
                            }
                        }
                    }
                }
            }
            if let Some(code) = self.progress.reading().triggered {
                let ceiling = self.runner.config.budget.token_ceiling();
                let mut detail = self.progress_detail();
                let generation = self.progress.generation();
                if self.checkpoint_allowed() {
                    if self
                        .checkpoint_recovery
                        .is_some_and(|(_, before)| before == generation)
                    {
                        detail = format!(
                            "stuck repeating work after the checkpoint found a recovery route; {detail}"
                        );
                    } else {
                        self.checkpoint_note = None;
                        match self.stop_checkpoint(limits, &detail).await? {
                            Checkpoint::ParentBudgetExhausted(error) => {
                                // The shape ceiling is why the checkpoint was asked; the
                                // pool is why it could not answer. Both facts travel in the
                                // same detail — dropping the shape would leave the reader
                                // unable to tell "the task is stuck" from "the budget ran
                                // out", and those have different next steps.
                                let report = self
                                    .finish_parent_budget_refusal(error, Some((code, detail)))
                                    .await?;
                                return Ok(RoundsOutcome::Terminal(Box::new(report)));
                            }
                            Checkpoint::Continue => {
                                self.checkpoint_recovery = Some((code, generation));
                                self.progress.acknowledge();
                                continue;
                            }
                            Checkpoint::Done(reason) => {
                                if let Some(report) = self.budget_check().await? {
                                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                                }
                                if !self.control.steering.close_if_empty() {
                                    self.progress.acknowledge();
                                    continue;
                                }
                                self.last_answer = reason.clone();
                                return Ok(RoundsOutcome::CheckpointDone(reason));
                            }
                            Checkpoint::Blocked(reason)
                            | Checkpoint::InvalidAdjudication(reason) => {
                                if !self.control.steering.close_if_empty() {
                                    self.progress.acknowledge();
                                    continue;
                                }
                                detail =
                                    format!("stuck repeating work; checkpoint: {reason}; {detail}");
                            }
                        }
                    }
                }
                if let Some(report) = self.budget_check().await? {
                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                }
                return Ok(RoundsOutcome::Terminal(Box::new(
                    self.budget_terminal(ceiling, code, detail).await?,
                )));
            }
            self.note_near_request_limit().await?;
            let mut context = self.build_context(limits, true).await?;
            // The endpoint's own count of the last round's prompt is the one measure that
            // cannot read low. When it, priced against **this** assembly through the same
            // shrink-adjusted floor the rest of the loop uses
            // ([`MeasuredRound::floor_for_window`]), plus the answer this turn reserves, is
            // already past the declared window, the next assembly is asked for a cut even
            // though this build's estimate says there is room (measured on `CTX-01`: 41,508
            // counted against 36,795 estimated for the same request, and the answer it
            // served had 4,096 tokens of room the prompt did not leave). Pricing it against
            // the assembly now built—not the previous round's stale count—credits a genuine
            // shrink instead of folding a prompt that fits; a measured count already at or
            // over the window is not shrunk below it. The cut is the remedy; if none is
            // legal, the assembly below says so and the request is not sent.
            //
            // The anchor is the *estimate's* calibration, not only the trigger's: the count
            // the endpoint reported for the last request, scaled to this one, is what this
            // prompt costs. When either reading says the answer has no room left, the prompt
            // is cut once and rebuilt rather than sent as it stands. One attempt: a second
            // reading still over the window ends the turn below instead of folding again,
            // because an estimator that reads three times low on one prompt will not be
            // repaired by a second cut.
            if self.anchor_says_over(context.estimated_tokens, limits)
                && context.fold_declined.is_none()
            {
                self.force_fold_next = true;
                context = self.build_context(limits, true).await?;
            }
            let (messages, request_extra_tokens) = self.request_messages(&context, true);
            // Everything the request carries beyond the assembly — the image payload, a
            // placeholder, a replayed refusal — is charged here, so the ceiling below is decided
            // on the prompt this request really sends and the composition prices the same bytes.
            let prompt_tokens = context
                .estimated_tokens
                .saturating_add(request_extra_tokens);
            // A prompt the endpoint counted over the window is not sent to find out. Either
            // the assembler needed a cut and found none, or the anchor says this prompt has
            // no room left for the answer: sending it asks the endpoint to refuse it (or, as
            // on `CTX-01`, to serve it with no room left for an answer, which fails as
            // `length_limit_exhausted` several requests later). The turn stops here.
            if self.prompt_is_over_window(&context, prompt_tokens, limits.context_window)
                || self.anchor_says_over(prompt_tokens, limits)
            {
                let measured = self
                    .measured_round
                    .map(|measured| measured.floor_for_window(prompt_tokens, limits.context_window))
                    .map_or("nothing measured".to_string(), |floor| {
                        format!("the endpoint counted at least {floor} tokens for this prompt")
                    });
                let detail = match context.fold_declined.as_ref() {
                    Some(decline) => format!(
                        "the prompt is over the declared context window of {} tokens and no cut \
                         can be made: this assembly estimated {} tokens ({} reserved for the \
                         answer), {measured}, and the fold found no legal cut ({}). Nothing was \
                         sent. Raise the declared window, shorten the task, or drop an attachment",
                        limits.context_window,
                        prompt_tokens,
                        decline.reserved_output_tokens,
                        decline.reason.as_str(),
                    ),
                    // No decline: the assembly's own estimate said the prompt fit, and the
                    // endpoint's count of the previous request is the only reading that
                    // said otherwise. A second cut would be folding for a number the
                    // assembler cannot see, so the turn says so instead.
                    None => format!(
                        "the prompt is over the declared context window of {} tokens by the \
                         endpoint's own count: this build estimates {} tokens, {measured}. \
                         Nothing was sent. Raise the declared window, shorten the task, or \
                         drop an attachment",
                        limits.context_window, prompt_tokens,
                    ),
                };
                let report = self.finish_context_overflow(detail).await?;
                return Ok(RoundsOutcome::Terminal(Box::new(report)));
            }
            // Three wire decisions, each from a declared fact and never from a guess: tools
            // withheld only when a source said the model cannot call them, reasoning off only
            // when a source said it cannot think, images only when a source said they are
            // accepted (D4.5-A9).
            let (_, tool_calling, thinking) = self.capability_states();
            let deadline = self.request_deadline();
            let suspend_thinking_this_round = self.round_reasoning_suspended;
            self.round_reasoning_suspended = false;
            let call = match self
                .model_call_with_recovery(
                    &context,
                    messages,
                    prompt_tokens,
                    !matches!(thinking, CapabilityState::Unsupported)
                        && !suspend_thinking_this_round,
                    deadline,
                    RequestIntent::Round,
                    !matches!(tool_calling, CapabilityState::Unsupported),
                    &mut rejected_prompt,
                )
                .await
            {
                Ok(call) => {
                    let delivered = outcome_delivered_images(&call);
                    self.settle_pending_sent_images(delivered)?;
                    call
                }
                // The recovery's declared shrinks are spent: this refuses before send and
                // settles the turn with a report, the same contract the old pre-check had.
                Err(LoopError::ContextOverflowRecovery(detail)) => {
                    self.settle_pending_sent_images(false)?;
                    let report = self.finish_context_overflow(detail).await?;
                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                }
                Err(error) => {
                    self.settle_pending_sent_images(false)?;
                    return Err(error);
                }
            };
            match call {
                ModelCall::Cancelled => {
                    return Ok(RoundsOutcome::Terminal(Box::new(
                        self.cancel_terminal().await?,
                    )));
                }
                ModelCall::TimedOut => {
                    // A deadline that fired is not an internal error (H0-A12). When the
                    // ceiling that fired was the turn's own wall clock, the terminal is the
                    // budget's — the same one `budget_check` would have produced a moment
                    // later, with the same delivery path (a turn that ran out of time may
                    // still ask once for the words). Only a request that outlived the
                    // configured request cap is a provider fact instead.
                    let (code, detail) = self.deadline_reason(deadline);
                    if code == "budget_wall_clock" {
                        let ceiling = self.runner.config.budget.token_ceiling();
                        let report = self.budget_terminal(ceiling, code, detail).await?;
                        return Ok(RoundsOutcome::Terminal(Box::new(report)));
                    }
                    // W8-BUDGET ②: a request the endpoint served too slowly stops the
                    // turn, and the artifacts already on disk still get their own verdict.
                    let report = self.finish_request_cap(code, detail).await?;
                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                }
                ModelCall::IdleTimeout(error, fact) => {
                    // A cancelled turn settles as cancelled, never as the failure the
                    // watchdog happened to race with the Stop.
                    if self.cancelled() {
                        return Ok(RoundsOutcome::Terminal(Box::new(
                            self.cancel_terminal().await?,
                        )));
                    }
                    // The remedy follows the silence, not the error class (`idle`
                    // module docs):
                    //
                    // * before the first chunk (and past the wide thinking
                    //   allowance) nothing was produced, so a bounded re-ask
                    //   replays nothing — the transient recovery class, up to
                    //   five retries with exponential backoff, on the same gate
                    //   as the empty completion;
                    // * mid-stream the user has already read the first half, and
                    //   a retry would repeat or contradict it. Never retried: the
                    //   turn ends honestly, with what streamed left in place.
                    let retryable_phase = matches!(
                        fact.phase,
                        idle::IdlePhase::BeforeFirstChunk | idle::IdlePhase::LongThinking
                    );
                    if retryable_phase
                        && fact.stopped_attempts.is_some()
                        && self.stream_idle_retry_allowed()
                    {
                        let attempt_index = self.stream_idle_retries;
                        self.stream_idle_retries += 1;
                        // P1-11: the first thing that went wrong on this turn, recorded
                        // where it happened — the re-ask may succeed, and a later
                        // failure must not claim the turn went wrong only at the end.
                        self.note_failure(
                            pet_kernel::event::REASON_STREAM_IDLE_TIMEOUT,
                            &format!(
                                "{}; bounded re-ask {}/{} was issued",
                                fact.summary(),
                                self.stream_idle_retries,
                                super::model::STREAM_IDLE_RETRY_LIMIT,
                            ),
                        );
                        self.control.display.diagnostic(
                            &self.identity,
                            "progress",
                            &format!(
                                "{}; asking again after backoff (re-ask {}/{})",
                                fact.summary(),
                                self.stream_idle_retries,
                                super::model::STREAM_IDLE_RETRY_LIMIT,
                            ),
                        );
                        if !self.wait_retry_backoff(attempt_index).await {
                            return Ok(RoundsOutcome::Terminal(Box::new(
                                self.cancel_terminal().await?,
                            )));
                        }
                        continue;
                    }
                    let retry_note = if retryable_phase && fact.stopped_attempts.is_none() {
                        "It was not re-asked: the previous provider attempt did not acknowledge stopping".to_string()
                    } else if retryable_phase {
                        self.stream_idle_retry_refusal()
                    } else {
                        "It was not re-asked: a stream that had already produced output \
                         would be repeated, and the user has seen the first half"
                            .to_string()
                    };
                    let detail = bounded(
                        &format!(
                            "{}{:?}: {}",
                            stage_prefix(&error),
                            error.class,
                            fact.terminal_detail(&retry_note),
                        ),
                        REASON_DETAIL_LIMIT,
                    );
                    let reason = ReasonCode::new(
                        pet_kernel::event::REASON_STREAM_IDLE_TIMEOUT,
                        Some(&detail),
                    );
                    if retryable_phase {
                        match self.review_before_delivery(limits).await? {
                            ReviewGate::Proceed => {}
                            ReviewGate::Reopen => {
                                self.reopen_for_rework();
                                continue;
                            }
                            ReviewGate::ParentBudgetExhausted(error) => {
                                let report = self.finish_parent_budget_refusal(error, None).await?;
                                return Ok(RoundsOutcome::Terminal(Box::new(report)));
                            }
                        }
                    }
                    let report = if fact.stopped_attempts.is_some() {
                        self.settle_interrupted_request(reason).await?
                    } else {
                        self.finish_failed(vec![reason]).await?
                    };
                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                }
                ModelCall::Failed(error) => {
                    // The shared pool refused this request **before it was sent**: no
                    // endpoint saw it, so it is not a model call and not a verdict on the
                    // work either. A turn may already have committed what its own criterion
                    // verifies, so the refusal takes the budget-stop rule — the verifier
                    // gets its one chance on what exists, and only a pass completes the
                    // turn. Exact class match; nothing here reads the message text. Every
                    // other provider error keeps the bare failure below, and the overflow
                    // recovery below that is untouched.
                    if error.class == ProviderErrorClass::ParentBudgetExhausted {
                        let report = self.finish_parent_budget_refusal(error, None).await?;
                        return Ok(RoundsOutcome::Terminal(Box::new(report)));
                    }
                    // The one 400 that has a remedy the caller owns: the prompt did not fit.
                    // It is still not "retryable" — the retry policy never sees it, and the
                    // request that follows is a *different, smaller* one (D4.5-A9).
                    if pet_kernel::overflow::is_context_overflow(&error) {
                        if let Some(percent) = NEXT_SHRINK_PERCENTS
                            .get(self.overflow_recoveries as usize)
                            .copied()
                        {
                            self.overflow_recoveries += 1;
                            self.overflow_shrink_percent = percent;
                            self.force_fold_next = true;
                            let refused_tokens = rejected_prompt.unwrap_or(prompt_tokens);
                            self.control.display.diagnostic(
                                &self.identity,
                                "progress",
                                &format!(
                                    "the model's window refused the prompt; compacting to {percent}% of {refused_tokens}-token request and asking again"
                                ),
                            );
                            continue;
                        }
                        let detail = format!(
                            "the endpoint rejected {} request(s) of this turn as larger than its context window ({}); the bounded recovery spent all {} attempt(s) (window narrowed to {}%) and the prompt still did not fit. This is where the turn stops asking: raise the declared window, shorten the task, or drop an attachment",
                            self.model_calls,
                            bounded(&error.message, REASON_DETAIL_LIMIT / 3),
                            NEXT_SHRINK_PERCENTS.len(),
                            self.overflow_shrink_percent
                        );
                        let report = self.finish_context_overflow(detail).await?;
                        return Ok(RoundsOutcome::Terminal(Box::new(report)));
                    }
                    // The model's own output being unusable, not the endpoint rejecting
                    // the request: the prompt, the tools and the ceiling were all fine and
                    // a long argument string simply did not survive the wire as JSON
                    // (D4.5-PROTOCOL-RETRY). One bounded retry, carrying a note that names
                    // the problem; the malformed call was never dispatched, so earlier tool
                    // results in the transcript are not replayed by asking again.
                    if error.class == ProviderErrorClass::MalformedToolCall {
                        if self.malformed_call_retry_allowed() {
                            self.malformed_call_retries += 1;
                            // The first thing that went wrong on this turn, when it is:
                            // the retry may succeed, and a later failure must not be able to
                            // claim the turn went wrong only at the end (P1-11).
                            self.note_failure(
                                "provider_error",
                                &format!(
                                    "{} tool call's arguments were not valid JSON, so bounded \
                                     retry {}/{} was issued",
                                    stage_prefix(&error),
                                    self.malformed_call_retries,
                                    super::model::MALFORMED_CALL_RETRY_LIMIT,
                                ),
                            );
                            self.control.display.diagnostic(
                                &self.identity,
                                "progress",
                                &format!(
                                    "a tool call's arguments were not valid JSON; asking again \
                                     with a note that says so (retry {}/{})",
                                    self.malformed_call_retries,
                                    super::model::MALFORMED_CALL_RETRY_LIMIT,
                                ),
                            );
                            let note = malformed_call_note(&error.message);
                            self.write_malformed_call_note(note).await?;
                            continue;
                        }
                        let detail = bounded(
                            &format!(
                                "{}{:?}: {}{} ({} request(s) of this turn{}; {})",
                                stage_prefix(&error),
                                error.class,
                                error.message,
                                class_remedy(&error),
                                self.model_calls,
                                if self.malformed_call_retries > 0 {
                                    format!(
                                        ", {} retries were already issued",
                                        self.malformed_call_retries
                                    )
                                } else {
                                    String::new()
                                },
                                self.malformed_call_retry_refusal()
                            ),
                            REASON_DETAIL_LIMIT,
                        );
                        let report = self
                            .finish_failed(vec![ReasonCode::new("provider_error", Some(&detail))])
                            .await?;
                        return Ok(RoundsOutcome::Terminal(Box::new(report)));
                    }
                    // The stage the attempt failed in travels with the reason code
                    // (H0-A20): a request that never reached the endpoint and one that
                    // answered before breaking are different facts about the turn, and
                    // the class alone says neither.
                    let report = self.finish_provider_transport_failure(&error).await?;
                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                }
                ModelCall::Answered(outcome) => {
                    let mut outcome = outcome;
                    // StepStopping: the step's output has been read and the step is about to
                    // stop. A rewrite here is what the turn will close with, and it lands
                    // before the message is recorded, so the record and the delivery cannot
                    // disagree. A block is a policy denial: the verification follow-up
                    // ceiling is decided after the verifier runs, not here.
                    match self
                        .hook_point(
                            HookPoint::StepStopping,
                            HookPayload {
                                text: Some(outcome.text.clone()),
                                ..HookPayload::default()
                            },
                        )
                        .await?
                    {
                        HookStop::Continue(payload) => {
                            if let Some(text) = payload.text {
                                outcome.text = text;
                            }
                            // The directive this point states rides the next request, the
                            // same field every other point's directive uses. Only the text is
                            // this point's own; dropping the rest would make the chain's
                            // answer arrive at this seam and go no further.
                            if payload.directive.is_some() {
                                self.hook_directive = payload.directive;
                            }
                        }
                        HookStop::Cancelled => {
                            return Ok(RoundsOutcome::Terminal(Box::new(
                                self.cancel_terminal().await?,
                            )));
                        }
                        HookStop::OutOfTime => {
                            return Ok(RoundsOutcome::Terminal(Box::new(
                                self.hook_wall_clock_terminal().await?,
                            )));
                        }
                        HookStop::Blocked { hook_id, reason } => {
                            let report = self
                                .hook_block_terminal(HookPoint::StepStopping, &hook_id, &reason)
                                .await?;
                            return Ok(RoundsOutcome::Terminal(Box::new(report)));
                        }
                    }
                    // MessageAppending: the message about to be appended. Rewriting the text
                    // here changes what the conversation records and what the user finally
                    // reads, because it happens before either is written.
                    match self
                        .hook_point(
                            HookPoint::MessageAppending,
                            HookPayload {
                                text: Some(outcome.text.clone()),
                                ..HookPayload::default()
                            },
                        )
                        .await?
                    {
                        HookStop::Continue(payload) => {
                            if let Some(text) = payload.text {
                                outcome.text = text;
                            }
                            // The same one-request lifetime as at every other point: a
                            // directive stated beside the message travels, and is spent by
                            // the next request.
                            if payload.directive.is_some() {
                                self.hook_directive = payload.directive;
                            }
                        }
                        HookStop::Cancelled => {
                            return Ok(RoundsOutcome::Terminal(Box::new(
                                self.cancel_terminal().await?,
                            )));
                        }
                        HookStop::OutOfTime => {
                            return Ok(RoundsOutcome::Terminal(Box::new(
                                self.hook_wall_clock_terminal().await?,
                            )));
                        }
                        HookStop::Blocked { hook_id, reason } => {
                            let report = self
                                .hook_block_terminal(HookPoint::MessageAppending, &hook_id, &reason)
                                .await?;
                            return Ok(RoundsOutcome::Terminal(Box::new(report)));
                        }
                    }
                    // Two durable statements say "the model read what this request carried":
                    // the model-message record and the async inputs' receipt. Neither may be
                    // written for a reply whose own finish reason says the endpoint ended the
                    // request instead of answering it (`Error`/`ContentFilter`/`Cancelled`
                    // arrive as ordinary outcomes). Accepting such a receipt would report a
                    // result the model never saw as delivered, so the block stays pending and
                    // is offered again by the next request or turn (§16.3 T2). A served reply
                    // — including a length cut, whose text the continuation builds on — keeps
                    // both, recorded here rather than at assembly time so a request that
                    // failed or timed out can still carry the same block on the next attempt.
                    if outcome_served(&outcome) {
                        self.record_served_reply(&outcome).await?;
                    }
                    // What the endpoint counted for the prompt it just served, kept beside
                    // this build's estimate of the same request. It is the floor under the
                    // next assembly: the estimator reads low on a growing conversation, and a
                    // prompt the endpoint already counted at the window's size may not be
                    // sent again unfolded.
                    if outcome.usage.is_measured() && outcome.usage.input_tokens > 0 {
                        self.measured_round = Some(MeasuredRound {
                            estimated: prompt_tokens,
                            measured: outcome.usage.input_tokens,
                        });
                    }
                    // P1-13: the round's spend is now booked, so this is the moment the
                    // running numbers moved. Reported here rather than only at the end,
                    // because a turn that ends on its budget must have been readable while
                    // it was still running.
                    self.report_running_budget();
                    // Held *before* the resource trigger: an answer that has arrived is
                    // the turn's delivery, and a terminal that follows the same round
                    // must not hand the user an empty body the model already filled.
                    // The real run that made this a rule read `budget_tokens` on the
                    // round its answer landed in and reported `completed_verified` with
                    // no text at all.
                    if outcome_delivers_body(&outcome) {
                        self.last_answer = outcome.text.clone();
                    }
                    // A resource trigger is checked before the answer is accepted: a
                    // turn that has spent its budget must not carry on as if it had
                    // not. What it ends as is decided by `budget_terminal` — a
                    // declared verification that passes still completes it, with the
                    // budget fact on the record. With the builtin step-ceiling hook
                    // active, the request gate is left to the next `StepStarting`; token
                    // and wall-clock gates still stop the reply here.
                    if let Some(report) = self.budget_check_after_reply().await? {
                        return Ok(RoundsOutcome::Terminal(Box::new(report)));
                    }
                    match outcome.finish_reason {
                        FinishReason::ToolUse => {
                            if outcome.tool_calls.is_empty() {
                                let report = self
                                    .finish_failed(vec![ReasonCode::new(
                                        "internal_error",
                                        Some("finish_reason=tool_use with no tool call"),
                                    )])
                                    .await?;
                                return Ok(RoundsOutcome::Terminal(Box::new(report)));
                            }
                            // P1-9: a contiguous run of calls that each declare
                            // `read_only && concurrent_safe` reaches the execute point
                            // together — see [`TurnSession::dispatch_groups`]. With the
                            // switch off every group is one call, which is the serial
                            // dispatch this loop always did.
                            //
                            // ToolBatchStarting: the reply's calls, before any of them is
                            // prepared. Harness-level, so a rewrite changes arguments only —
                            // the registry refuses a rewrite that would move a call's
                            // identity, and a block means nothing was dispatched at all.
                            let mut drafts = outcome.tool_calls.clone();
                            // Count even a refused spawn for the delegation reminder, so the
                            // harness does not remind after the model already tried to spawn.
                            self.fish_spawn_seen |= drafts
                                .iter()
                                .any(|call| call.tool_name == pet_tools::tasks::SPAWN_TOOL);
                            match self
                                .hook_point(
                                    HookPoint::ToolBatchStarting,
                                    HookPayload {
                                        calls: Some(drafts.clone()),
                                        ..HookPayload::default()
                                    },
                                )
                                .await?
                            {
                                HookStop::Continue(payload) => {
                                    if let Some(calls) = payload.calls {
                                        drafts = calls;
                                    }
                                    // The batch a hook just rewrote may come with a line for
                                    // the next request. It is the same one-request field the
                                    // other loop points use, so it travels here too; the
                                    // spelling of this point's answer is a `calls` rewrite,
                                    // not the whole of what it may say.
                                    if payload.directive.is_some() {
                                        self.hook_directive = payload.directive;
                                    }
                                }
                                HookStop::Cancelled => {
                                    self.record_cancelled_calls(&outcome.tool_calls).await?;
                                    return Ok(RoundsOutcome::Terminal(Box::new(
                                        self.cancel_terminal().await?,
                                    )));
                                }
                                HookStop::OutOfTime => {
                                    // Nothing was dispatched: the stop is the turn's clock, so
                                    // the reply's calls are recorded as not started and the
                                    // turn ends with the budget terminal.
                                    self.record_timed_out_calls(&outcome.tool_calls).await?;
                                    return Ok(RoundsOutcome::Terminal(Box::new(
                                        self.hook_wall_clock_terminal().await?,
                                    )));
                                }
                                HookStop::Blocked { hook_id, reason } => {
                                    // Nothing was dispatched: the whole reply is recorded as
                                    // never started, the same shape a group-level block gives
                                    // the calls behind it.
                                    self.record_blocked_calls(
                                        &outcome.tool_calls,
                                        HookPoint::ToolBatchStarting,
                                        &hook_id,
                                        &reason,
                                    )
                                    .await?;
                                    let report = self
                                        .hook_block_terminal(
                                            HookPoint::ToolBatchStarting,
                                            &hook_id,
                                            &reason,
                                        )
                                        .await?;
                                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                                }
                            }
                            for group in self.dispatch_groups(&drafts) {
                                let stop = if group.end - group.start > 1 {
                                    self.run_tool_batch(&drafts[group.clone()]).await?
                                } else {
                                    self.run_tool_call(&drafts[group.start]).await?
                                };
                                // P1-13: one reading per dispatched step, which is the
                                // granularity a "still running, N of M" display needs —
                                // a tool step is what makes a turn look busy, and it is the
                                // only step whose completion the user can watch. A batch of
                                // read-only calls is one step; each of its calls still wrote
                                // its own records above.
                                self.report_running_budget();
                                match stop {
                                    ToolStop::Continue => {}
                                    ToolStop::Cancelled => {
                                        // The calls after this group were asked for in the
                                        // same reply and never reached: without a record each
                                        // the turn drops them silently, and the store reports
                                        // a reply that asked for less than it did.
                                        self.record_cancelled_calls(&drafts[group.end..]).await?;
                                        return Ok(RoundsOutcome::Terminal(Box::new(
                                            self.cancel_terminal().await?,
                                        )));
                                    }
                                    ToolStop::OutOfTime => {
                                        // The same reason as above, with the budget's own
                                        // terminal: the clock ran out while a hook ran, so the
                                        // reply's remaining calls are recorded as never started.
                                        self.record_timed_out_calls(&drafts[group.end..]).await?;
                                        return Ok(RoundsOutcome::Terminal(Box::new(
                                            self.hook_wall_clock_terminal().await?,
                                        )));
                                    }
                                    ToolStop::Blocked {
                                        point,
                                        hook_id,
                                        reason,
                                    } => {
                                        // The same reason as above, and the same shape: a turn
                                        // a hook ended must still record the calls of the
                                        // reply it never reached.
                                        self.record_blocked_calls(
                                            &drafts[group.end..],
                                            point,
                                            &hook_id,
                                            &reason,
                                        )
                                        .await?;
                                        let report = self
                                            .hook_block_terminal(point, &hook_id, &reason)
                                            .await?;
                                        return Ok(RoundsOutcome::Terminal(Box::new(report)));
                                    }
                                }
                                if self.cancelled() {
                                    // The calls after this group were asked for in the same
                                    // reply and never reached: without a record each the
                                    // turn drops them silently, and the store reports a
                                    // reply that asked for less than it did.
                                    self.record_cancelled_calls(&drafts[group.end..]).await?;
                                    return Ok(RoundsOutcome::Terminal(Box::new(
                                        self.cancel_terminal().await?,
                                    )));
                                }
                            }
                            // StepContinuing: the tool step is finished and the loop is
                            // about to start another one. A directive stated here rides the
                            // next step's request; a block ends the turn instead of
                            // continuing it.
                            match self
                                .hook_point(HookPoint::StepContinuing, HookPayload::default())
                                .await?
                            {
                                HookStop::Continue(payload) => {
                                    if payload.directive.is_some() {
                                        self.hook_directive = payload.directive;
                                    }
                                }
                                HookStop::Cancelled => {
                                    return Ok(RoundsOutcome::Terminal(Box::new(
                                        self.cancel_terminal().await?,
                                    )));
                                }
                                HookStop::OutOfTime => {
                                    return Ok(RoundsOutcome::Terminal(Box::new(
                                        self.hook_wall_clock_terminal().await?,
                                    )));
                                }
                                HookStop::Blocked { hook_id, reason } => {
                                    let report = self
                                        .hook_block_terminal(
                                            HookPoint::StepContinuing,
                                            &hook_id,
                                            &reason,
                                        )
                                        .await?;
                                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                                }
                            }
                        }
                        FinishReason::Stop => {
                            if outcome.text.trim().is_empty() {
                                // Reasoning without text keeps its own classification
                                // (D4.5-A5), even if the turn has already run tools.
                                if !outcome.reasoning.trim().is_empty() {
                                    let report = self
                                        .finish_failed(vec![ReasonCode::new(
                                            "reasoning_only_no_text",
                                            Some(
                                                "the model stopped without answer text; retry with a \
                                                 shorter prompt or a model that emits text blocks",
                                            ),
                                        )])
                                        .await?;
                                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                                }
                                if self.tool_executions > 0 && self.operations_ended_clean() {
                                    if !self.control.steering.is_empty()
                                        || (!self.runner.config.turn_checkpoints
                                            && !self.control.steering.close_if_empty())
                                    {
                                        continue;
                                    }
                                    let count = self.tool_executions;
                                    let unit = if count == 1 {
                                        "operation"
                                    } else {
                                        "operations"
                                    };
                                    let answer = format!(
                                        "Ran {count} tool {unit}; the model stopped without a summary."
                                    );
                                    self.last_answer = answer.clone();
                                    return Ok(RoundsOutcome::Answered(answer));
                                }
                                if self.empty_completion_retry_allowed() {
                                    self.empty_completions += 1;
                                    // P1-11: whatever ends this turn later, the turn first
                                    // went wrong here, and the terminal has to be able to
                                    // say so — the closing branch only knows its own code.
                                    self.note_failure(
                                        "empty_response",
                                        &format!(
                                            "the provider completed with no text, no reasoning \
                                             and no tool call on request {}; bounded retry {}/{} \
                                             was issued",
                                            self.model_calls,
                                            self.empty_completions,
                                            super::model::EMPTY_COMPLETION_RETRY_LIMIT,
                                        ),
                                    );
                                    self.control.display.diagnostic(
                                        &self.identity,
                                        "progress",
                                        &format!(
                                            "the provider returned an empty completion; asking \
                                             again (retry {}/{})",
                                            self.empty_completions,
                                            super::model::EMPTY_COMPLETION_RETRY_LIMIT,
                                        ),
                                    );
                                    continue;
                                }
                                let detail = bounded(
                                    &format!(
                                        "the provider completed with no text, no reasoning and no \
                                         tool call after {} request(s){}; {}",
                                        self.model_calls,
                                        if self.empty_completions > 0 {
                                            format!(
                                                " ({} retries were already issued)",
                                                self.empty_completions
                                            )
                                        } else {
                                            String::new()
                                        },
                                        self.empty_completion_retry_refusal()
                                    ),
                                    REASON_DETAIL_LIMIT,
                                );
                                let report = self
                                    .finish_failed(vec![ReasonCode::new(
                                        "empty_response",
                                        Some(&detail),
                                    )])
                                    .await?;
                                return Ok(RoundsOutcome::Terminal(Box::new(report)));
                            }
                            if !self.control.steering.is_empty()
                                || (!self.runner.config.turn_checkpoints
                                    && !self.control.steering.close_if_empty())
                            {
                                self.reopen_for_rework();
                                continue;
                            }
                            self.last_answer = outcome.text.clone();
                            return Ok(RoundsOutcome::Answered(outcome.text));
                        }
                        FinishReason::Length => {
                            // A work round whose tool call was cut off at the output ceiling,
                            // or whose whole output budget went to reasoning without text or
                            // a call, is not a final answer. Retrying the round once with
                            // thinking suspended keeps the same output budget and the tool
                            // table, gives the budget to the tool call or reply instead of
                            // the reasoning, and leaves the bounded no-tool continuations
                            // for a real ending. Both shapes share that one work-round retry.
                            let cut_tool_call = super::finish::length_cut_tool_call(&outcome);
                            let reasoning_only = !cut_tool_call
                                && !matches!(tool_calling, CapabilityState::Unsupported)
                                && !self.request_declarations().is_empty()
                                && super::finish::reasoning_exhausted_output(
                                    &outcome,
                                    self.last_request_max_tokens,
                                );
                            if cut_tool_call || reasoning_only {
                                if !self.length_thinking_off_used {
                                    if self.reasoning_downgrade_expressible() {
                                        self.length_thinking_off_used = true;
                                        self.round_reasoning_suspended = true;
                                        if cut_tool_call {
                                            self.write_note(
                                                "output-limit-tool-call",
                                                0,
                                                "Your previous reply hit the output limit while writing a \
                                                 tool call, so that incomplete call was discarded and was \
                                                 not executed. Thinking has been turned off for this retry so \
                                                 the same output budget goes to the work. Reissue the tool \
                                                 call now; if a file is too large for one call, write it in \
                                                 smaller pieces instead of embedding all of it in one call."
                                                    .to_string(),
                                            )
                                            .await?;
                                            self.control.display.diagnostic(
                                                &self.identity,
                                                "progress",
                                                "the output limit cut off a tool call before it completed; \
                                                 retrying the round with thinking off and the same output \
                                                 budget",
                                            );
                                        } else {
                                            self.write_note(
                                                "output-limit-reasoning-only",
                                                0,
                                                "Your previous reply hit the output limit while thinking, \
                                                 so no answer text and no tool call were produced and \
                                                 nothing was executed. Thinking has been turned off for this \
                                                 retry so the same output budget goes to the work. Reissue \
                                                 the tool call now if work remains, or give your answer; if a \
                                                 file is too large for one call, write it in smaller pieces \
                                                 instead of embedding all of it in one call."
                                                    .to_string(),
                                            )
                                            .await?;
                                            self.control.display.diagnostic(
                                                &self.identity,
                                                "progress",
                                                "the output limit was exhausted by reasoning without \
                                                 text or a tool call; retrying the round with thinking \
                                                 off and the tools kept",
                                            );
                                        }
                                        continue;
                                    }
                                    // The dialect cannot spell "do not think": a work-round
                                    // retry would repeat the same shape while claiming a
                                    // downgrade that never went on the wire. Fall through to
                                    // the existing length-exhausted handling below.
                                } else {
                                    let detail = if cut_tool_call {
                                        "the output ceiling cut off a tool call again after the \
                                         turn's one thinking-off retry was already used; the turn \
                                         stops here without a tools-withheld finalization request"
                                    } else {
                                        "the output ceiling was exhausted by reasoning again \
                                         after the turn's one thinking-off retry was already \
                                         used; the turn stops here without a tools-withheld \
                                         finalization request"
                                    };
                                    self.note_failure("length_limit_exhausted", detail);
                                    let report = self
                                        .finish_length_exhausted(
                                            vec![ReasonCode::new(
                                                "length_limit_exhausted",
                                                Some(detail),
                                            )],
                                            None,
                                        )
                                        .await?;
                                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                                }
                            }
                            // `Length` with surviving accepted calls is an incomplete batch
                            // (never run the partial batch), and a Length reply that pruned
                            // tool calls is unfinished tool work even when preamble text was
                            // written. Neither is a prose answer to hand to tools-withheld
                            // `finalize_length`. Continue as a bounded normal work round with
                            // tools attached and let the model reissue complete calls through
                            // the ordinary prepare/permission/execute path. `loop` top enforces
                            // cancel, steering and budget on every continuation.
                            let tool_work_cut = !outcome.tool_calls.is_empty()
                                || self.last_round_pruned_tool_calls > 0;
                            if tool_work_cut {
                                let tools_on_wire =
                                    !matches!(tool_calling, CapabilityState::Unsupported)
                                        && !self.request_declarations().is_empty();
                                if tools_on_wire
                                    && self.length_work_continuations
                                        < super::finish::MAX_LENGTH_CONTINUATIONS
                                {
                                    self.length_work_continuations += 1;
                                    self.write_note(
                                        "output-limit-tool-call",
                                        self.length_work_continuations,
                                        "Your previous reply hit the output limit (length) with an unfinished tool call or tool-call batch. Incomplete tool calls were discarded and nothing from that reply was executed, including any complete-looking sibling calls. The tool table is still attached. Reissue the complete tool call(s) you still need now; if a file is too large for one call, write it in smaller pieces instead of embedding all of it in one call."
                                            .to_string(),
                                    )
                                    .await?;
                                    self.control.display.diagnostic(
                                        &self.identity,
                                        "progress",
                                        &format!(
                                            "the output limit left unfinished tool work; asking again with tools attached ({}/{} bounded work continuations)",
                                            self.length_work_continuations,
                                            super::finish::MAX_LENGTH_CONTINUATIONS
                                        ),
                                    );
                                    continue;
                                }
                                self.invalidate_delivery_candidate();
                                let detail = if tools_on_wire {
                                    format!(
                                        "the provider hit the output limit with unfinished or incomplete tool work again after {} bounded tools-attached work continuations; no partial or incomplete batch was executed and the turn stops with length_limit_exhausted instead of a prose finalization",
                                        self.length_work_continuations
                                    )
                                } else {
                                    "the provider stopped at the output limit with an incomplete tool-call batch while tool calling was unavailable for this turn; no partial batch was executed and no tools were offered on a continuation"
                                        .to_string()
                                };
                                self.note_failure("length_limit_exhausted", &detail);
                                let report = self
                                    .finish_length_exhausted(
                                        vec![ReasonCode::new(
                                            "length_limit_exhausted",
                                            Some(&detail),
                                        )],
                                        None,
                                    )
                                    .await?;
                                return Ok(RoundsOutcome::Terminal(Box::new(report)));
                            }
                            // P1-11: the output ceiling is what went wrong first. The
                            // bounded finalization that follows decides how this turn ends —
                            // and without this line a timed-out continuation reported
                            // `[finalization_timeout, length_limit_exhausted]`, which reads
                            // as "the turn failed at finalization" and buries the cause.
                            self.note_failure(
                                "length_limit_exhausted",
                                "the provider stopped at the output ceiling, so bounded \
                                 no-tool continuations followed",
                            );
                            match self.finalize_length(&outcome).await? {
                                FinalizationResult::Recovered(text) => {
                                    if !self.control.steering.is_empty()
                                        || (!self.runner.config.turn_checkpoints
                                            && !self.control.steering.close_if_empty())
                                    {
                                        self.reopen_for_rework();
                                        continue;
                                    }
                                    self.last_answer = text.clone();
                                    return Ok(RoundsOutcome::Answered(text));
                                }
                                FinalizationResult::Cancelled => {
                                    return Ok(RoundsOutcome::Terminal(Box::new(
                                        self.cancel_terminal().await?,
                                    )));
                                }
                                FinalizationResult::Failed { codes, partial } => {
                                    let report =
                                        self.finish_length_exhausted(codes, partial).await?;
                                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                                }
                            }
                        }
                        FinishReason::Cancelled => {
                            return Ok(RoundsOutcome::Terminal(Box::new(
                                self.cancel_terminal().await?,
                            )));
                        }
                        FinishReason::ContentFilter | FinishReason::Error => {
                            let report = self
                                .finish_failed(vec![ReasonCode::new(
                                    "provider_error",
                                    Some(&format!(
                                        "the provider ended the turn with {:?}",
                                        outcome.finish_reason
                                    )),
                                )])
                                .await?;
                            return Ok(RoundsOutcome::Terminal(Box::new(report)));
                        }
                    }
                }
            }
        }
    }

    pub(super) fn admit_steering(&mut self, close: bool) -> Result<Vec<String>, LoopError> {
        Ok(self
            .admit_steering_with_origins(close)?
            .into_iter()
            .map(|(id, _)| id)
            .collect())
    }

    fn admit_steering_with_origins(
        &mut self,
        close: bool,
    ) -> Result<Vec<(String, SteeringOrigin)>, LoopError> {
        let (admitted, events_written) = crate::recovery::flush_steering(
            self.store(),
            &self.identity,
            self.control.steering.as_ref(),
            self.control.display.as_ref(),
            close,
        )?;
        self.confirm_steering_drained();
        self.events_written += events_written;
        self.record_admitted_origins(admitted)
    }

    /// Admits the pending real-user corrections for the wrap-up request while holding their
    /// terminal receipt state back.
    ///
    /// The budget wrap-up must carry the correction into the very request that answers it, so the
    /// intent has to enter the branch before the request is assembled. But a request that cannot
    /// be sent (a context overflow, say) must not leave the correction reported as processed by
    /// the model — so the admission writes only the intent and the `accepted` receipt, leaving the
    /// terminal verdict to whoever observes the request outcome. The returned handles are what a
    /// sent request settles `drained`; an unsent one drops them and lets the closing pass defer
    /// the still-pending row (`admit_steering(true)` at terminal time).
    pub(super) fn admit_steering_provisional(
        &mut self,
    ) -> Result<ProvisionalSteeringAdmission, LoopError> {
        let (admitted, settlements, events_written) = crate::recovery::flush_steering_provisional(
            self.store(),
            &self.identity,
            self.control.steering.as_ref(),
            self.control.display.as_ref(),
        )?;
        self.confirm_steering_drained();
        self.events_written += events_written;
        let origins = self.record_admitted_origins(admitted)?;
        Ok((origins, settlements))
    }

    /// Confirms the adopted generations to the async input source, if one is attached.
    fn confirm_steering_drained(&self) {
        if let Some(source) = self.runner.async_inputs.as_ref() {
            pet_kernel::failpoint::hit(pet_kernel::failpoint::STEERING_BEFORE_DRAIN_CONFIRMATION);
            let mut confirm = |generation: Option<u64>| match generation {
                Some(generation) => source.steering_drained_at(&self.identity, generation),
                None => source.steering_drained(&self.identity),
            };
            self.control.steering.confirm_drained(&mut confirm);
        }
    }

    /// Resolves the durable origin (and, for a user correction, the text a review pass shows) of
    /// each admitted submission, recording machine continuations and noting user corrections.
    fn record_admitted_origins(
        &mut self,
        admitted: Vec<String>,
    ) -> Result<Vec<(String, SteeringOrigin)>, LoopError> {
        if admitted.is_empty() {
            return Ok(Vec::new());
        }
        let mut result = Vec::with_capacity(admitted.len());
        for id in admitted {
            let queued_origin = self.control.steering.steering_origin(&id);
            // A machine continuation needs no durable text: its origin is already known and
            // nothing here reads its body. Only a user correction is looked up, and only by
            // the fact the flush just wrote — never by decoding the branch log.
            let (durable_origin, text) = if queued_origin.is_machine() {
                (None, None)
            } else {
                match self.steering_fact(&id)? {
                    Some((origin, text)) => (Some(origin), text),
                    None => (None, None),
                }
            };
            let origin = if queued_origin.is_machine() {
                queued_origin
            } else {
                durable_origin.unwrap_or(SteeringOrigin::User)
            };
            if origin.is_machine() {
                let _ = self.fish_review.take_machine_steering(&id);
                result.push((id, origin));
                continue;
            }
            if self.fish_review.take_machine_steering(&id) {
                result.push((
                    id,
                    SteeringOrigin::Machine(crate::brokers::MachineSteeringKind::Other),
                ));
                continue;
            }
            if let Some(text) = text {
                self.fish_review.note_user_steering(id.clone(), text);
            }
            result.push((id, origin));
        }
        Ok(result)
    }

    /// The durable fact behind one admitted correction: its origin, and for a user
    /// correction the text a review pass would show.
    ///
    /// Keyed by the submission itself: the admission row names the intent event the flush
    /// wrote, so admitting one correction costs one admission read, one intent row and (for a
    /// user correction) one blob. Decoding the branch log — or re-reading every steering blob
    /// the turn ever wrote — is what made admitting a correction cost grow with the
    /// conversation.
    fn steering_fact(
        &self,
        submission_id: &str,
    ) -> Result<Option<(SteeringOrigin, Option<String>)>, LoopError> {
        let dedup = pet_kernel::ids::DedupKey::from_identity(&self.identity, submission_id);
        let Some(admitted_event_id) = self
            .store()
            .admission(&dedup)?
            .and_then(|entry| entry.admitted_event_id)
        else {
            return Ok(None);
        };
        let Some(event) = self.store().event_by_id(&admitted_event_id)? else {
            return Ok(None);
        };
        let origin = SteeringOrigin::classify(submission_id, Some(&event.payload));
        let text = event.payload["contentRef"]["digest"]
            .as_str()
            .and_then(|digest| self.store().get_blob(digest).ok())
            .map(|bytes| String::from_utf8_lossy(&bytes).into_owned());
        Ok(Some((origin, text)))
    }

    pub(super) async fn admit_user_intent(
        &mut self,
        original_user_text: Option<&str>,
    ) -> Result<EventEnvelope, LoopError> {
        self.fish_review.note_original_user_text(original_user_text);
        let content = self.request.content.clone();
        // The intent event names all three refs at once, so their claims end together when it
        // commits; identical text (a plain UI turn's `content` and `userTextRef`) is one blob
        // and therefore one claim.
        let mut intent_blobs = Vec::new();
        let content_ref = land_owned_blob(self.store(), &mut intent_blobs, content.as_bytes())?;
        let mut payload = json!({
            "submissionId": self.request.submission_id,
            "acceptanceReceiptRef": self.request.receipt.receipt_id,
            "intentKind": match self.request.intent_kind {
                IntentKind::UserMessage => "user_message",
                IntentKind::Steering => "steering",
                IntentKind::Command => "command",
            },
            "sourceKind": self.source_kind_name(),
            "payloadDigest": self.request.payload_digest,
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": content_ref,
        });
        if !self.request.attachments.is_empty() {
            payload["attachments"] = json!(self.request.attachments);
        }
        if let Some((source, text)) = &self.application_source {
            payload["applicationSource"] = source.clone();
            let mut reference = land_owned_blob(self.store(), &mut intent_blobs, text.as_bytes())?;
            reference.preview = None;
            payload["committedTextRef"] = json!(reference);
        }
        if let Some(text) = original_user_text {
            let mut reference = land_owned_blob(self.store(), &mut intent_blobs, text.as_bytes())?;
            reference.preview = None;
            payload["userTextRef"] = json!(reference);
            payload["userTextVersion"] = json!(1);
            if !self.snapshot.workspace_id.is_empty() {
                payload["workspaceId"] = json!(self.snapshot.workspace_id);
            }
            payload["personaId"] =
                json!(self.runner.memory_persona.as_deref().unwrap_or("assistant"));
        }
        let written = self.emit_intent(payload)?;
        // The intent record names every digest above, so each claim is spent.
        for put in intent_blobs {
            put.adopt();
        }
        Ok(written)
    }

    /// Records which memory rows this turn was given, in the store's audit log.
    ///
    /// The turn's event vocabulary is closed (`contracts/events.schema.json`), and the two
    /// question events are the only ones this lane adds. That leaves the question "what was
    /// the model actually shown?" — which §16.2 answers with "record the snapshot, do not
    /// reconstruct it later". The audit log is where an operational fact that is not part of
    /// the turn's lifecycle belongs, and it is durable and queryable without widening the
    /// event contract.
    fn record_memory_injection(&mut self) {
        let Some(injection) = self.memory.as_ref() else {
            return;
        };
        if injection.refs.is_empty() && injection.omitted == 0 {
            return;
        }
        let detail = serde_json::json!({
            "turnId": self.turn_id,
            "sessionId": self.identity.session_id,
            "refs": injection.refs,
            "omitted": injection.omitted,
            "scopes": injection.scopes,
        });
        if self.store().audit("memory_injected", detail).is_err() {
            self.control.display.diagnostic(
                &self.identity,
                "warning",
                "memory: the rows this turn was given could not be written to the audit log",
            );
        }
    }

    /// Hands the model one bounded sentence about the tool call it could not make.
    ///
    /// This is the whole content of the retry (D4.5-PROTOCOL-RETRY): the same
    /// conversation plus one note at its end — never a byte-identical re-send. The
    /// identical prompt produced the identical strategy, and the strategy is what failed:
    /// the real runs died on a long `exec.run` argument string
    /// (`evidence/45/d1-coding/runs/d1c-s2d`, `d1c-s2f`). So the note names the problem and
    /// one remedy that exists in this registry (`fs.write` a file, then `exec.run` the
    /// file).
    ///
    /// Where it lands is what keeps the cost predictable: a `user_intent` is history, and the
    /// newest record is assembled into the context's **dynamic tail** (the turns before it make
    /// up the stable prefix). Neither half decides `cache_epoch`: since CACHE Task 1 the epoch
    /// is an identity — the requesting profile/provider/model/role/session/branch, the tool
    /// schema, the system prompt and the compaction summary (`crates/pet-context/src/lib.rs`,
    /// `compose`), never the messages. The prefix is therefore re-sent byte for byte, the note
    /// cannot invalidate it, and only the note's own tokens are a cache miss — which
    /// `tests/malformed_tool_arguments.rs` asserts on the recorded rows *and* on the two
    /// request bodies the endpoint received.
    ///
    /// `intentKind` stays `user_message` for the same reason as the verification
    /// follow-up: the schema closes that enum, and a machine-written note says what it is
    /// in its own ids (`malformed-tool-call-{n}`).
    pub(super) async fn write_malformed_call_note(
        &mut self,
        note: String,
    ) -> Result<(), LoopError> {
        let ordinal = self.malformed_call_retries;
        self.write_note("malformed-tool-call", ordinal, note)
            .await?;
        Ok(())
    }
}

#[cfg(test)]
mod hook_point_tests;

#[cfg(test)]
mod anchor_tests;

/// B-E4: the anchor's own remedy, on a real turn.
///
/// The branch these tests cover is the one in [`TurnSession::run_model_rounds`] that re-assembles
/// a prompt the *estimator* said fits because the *endpoint's* count of the previous request says
/// it does not: one forced cut, one rebuild, and then the ordinary rules. Three facts are
/// machine-checked here, and they are separate facts:
///
/// 1. the forced cut happens **exactly once** — one `context_compaction` record, never a second
///    cut for the same prompt;
/// 2. the rebuilt prompt is **really sent** — the request the endpoint is handed after the cut
///    carries the summary and leaves the whole answer reserve inside the window, and the row's own
///    measurement says so;
/// 3. when the one attempt cannot move the reading — here because the single-turn history has no
///    legal cut — the turn ends on the **existing** overflow terminal and no request follows it.
///
/// This is a real turn, not a simulation of one: `TurnRunner` over a real `Store`, the production
/// assembler and fold (`pet-context`), and the production `fs.read` tool through the production
/// dispatch pipeline. Only the provider is a stand-in, because the endpoint's count is the fact
/// this branch branches on: it states the window the fixture picks and reports the input count,
/// and it keeps every request it is handed so "the rebuilt prompt went out" is read off the wire.
///
/// The tool table is deliberately **one tool**. The catalog-degradation remedy can shrink the
/// declarations on the same assembly this branch is about, and a table of thirty tools would make
/// the fixture's arithmetic depend on how much schema happens to be attached that week — a fact
/// this test is not about. One production tool keeps the window arithmetic a statement about the
/// conversation.
#[cfg(test)]
mod anchored_fold_tests;

/// The claim rule [`land_owned_blob`] carries, checked against a real store and a real
/// retention pass rather than against a mock.
///
/// The mechanism (a `BlobPut` protects a digest from collection until it ends) lives in
/// `pet-store`; what these tests pin is the rule the turn's event writers rely on: one claim
/// per digest however many references an event makes to it, the claim holding the bytes
/// through a collection pass, and the claim ending on adopt or on drop so a committed record —
/// or nothing — is what decides the digest afterwards.
#[cfg(test)]
mod blob_ownership_tests {
    use super::land_owned_blob;
    use pet_kernel::event::Category;
    use pet_kernel::Identity;
    use pet_store::{NewEvent, RetentionPolicy, Store, StoreOptions};
    use serde_json::json;

    fn store(label: &str) -> (Store, std::path::PathBuf) {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-blob-claim-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        // A one-event window with a year of age: a settled turn's older records are eligible
        // on the very next pass, which is how a probe of their digests is forced.
        let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
        let mut options = StoreOptions::new(&root, "profile:claims", "instance:claims", 1);
        options.retention = Some(policy);
        (Store::open(options).expect("store opens"), root)
    }

    fn identity(turn: &str) -> Identity {
        Identity::new(
            "profile:claims",
            "instance:claims",
            1,
            "backend:test",
            "session:claims",
            "branch:main",
        )
        .with_turn(turn)
    }

    fn plain_event(id: &Identity, name: &str) -> NewEvent {
        NewEvent::new(
            format!("event:{name}"),
            Category::UserIntent,
            id,
            json!({
                "submissionId": "submission:claims",
                "acceptanceReceiptRef": "receipt:claims",
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
                "canonicalizationVersion": "g1-cjson-v1",
            }),
        )
    }

    /// A settled turn whose older record names `digest`, so the one-event window makes a
    /// pass remove that record and probe the digest for collection.
    fn seed_prunable_naming(store: &Store, turn: &str, blob: &pet_kernel::BlobRef) {
        let id = identity(turn);
        store
            .record_turn_start(&id, turn, Some(&format!("submission:{turn}")))
            .expect("turn start");
        let label = turn.replace(':', "-");
        let mut naming = plain_event(&id, &format!("{label}-names"));
        naming.payload["outputRef"] = serde_json::to_value(blob).expect("blob ref");
        let written = store
            .append_events(vec![naming, plain_event(&id, &format!("{label}-plain"))])
            .expect("append naming turn");
        let through = written.last().expect("written").sequence;
        store
            .publish_through("session:claims", "branch:main", through)
            .expect("publish naming turn");
        store
            .record_turn_terminal(turn, "completed", &format!("event:terminal-{label}"))
            .expect("settle naming turn");
    }

    #[test]
    fn identical_bytes_share_one_claim_and_a_new_digest_gets_its_own() {
        let (store, root) = store("share");
        let mut held = Vec::new();
        let first = land_owned_blob(&store, &mut held, b"the same text twice").expect("land");
        let again = land_owned_blob(&store, &mut held, b"the same text twice").expect("land");
        assert_eq!(first.digest, again.digest);
        assert_eq!(
            held.len(),
            1,
            "one claim per digest, never one per reference to it"
        );
        let other = land_owned_blob(&store, &mut held, b"a different text").expect("land");
        assert_ne!(other.digest, first.digest);
        assert_eq!(held.len(), 2);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_claim_holds_the_bytes_through_a_collection_pass_and_drop_releases_them() {
        let (store, root) = store("hold-release");
        let text = b"bytes one event is about to name";
        let mut held = Vec::new();
        let reference = land_owned_blob(&store, &mut held, text).expect("land");
        seed_prunable_naming(&store, "turn:old", &reference);

        let outcome = store.prune().expect("prune");
        assert!(outcome.pruned_rows >= 1, "{outcome:?}");
        assert_eq!(
            outcome.pruned_blobs, 0,
            "the claim still holds the digest: {outcome:?}"
        );
        assert_eq!(store.get_blob(&reference.digest).expect("bytes"), text);

        // A commit that never happened: dropping the claim is the whole release. The next
        // pass that probes the digest collects it.
        drop(held);
        seed_prunable_naming(&store, "turn:later", &reference);
        let outcome = store.prune().expect("prune");
        assert!(outcome.pruned_rows >= 1, "{outcome:?}");
        assert_eq!(
            outcome.pruned_blobs, 1,
            "no owner keeps the digest any more: {outcome:?}"
        );
        assert!(!store.blobs().exists(&reference.digest));
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn adopting_hands_the_digest_to_the_record_and_leaves_no_claim_behind() {
        let (store, root) = store("adopt");
        let text = b"bytes a committed record names";
        let mut held = Vec::new();
        let reference = land_owned_blob(&store, &mut held, text).expect("land");
        // This settled record stands in for the event the turn commits.
        seed_prunable_naming(&store, "turn:names", &reference);
        for put in held {
            put.adopt();
        }
        assert!(store
            .blob_is_referenced("profile:claims", &reference.digest)
            .expect("probe"));

        // Collection is now decided by the record alone: when the pass removes it, the bytes
        // go with it — an adopted claim adds nothing, so nothing is left holding them.
        let outcome = store.prune().expect("prune");
        assert!(outcome.pruned_rows >= 1, "{outcome:?}");
        assert_eq!(
            outcome.pruned_blobs, 1,
            "the committed record was the only reference and it is spent: {outcome:?}"
        );
        assert!(!store.blobs().exists(&reference.digest));
        let _ = std::fs::remove_dir_all(&root);
    }
}
