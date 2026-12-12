use super::checkpoint::Checkpoint;
use super::context::NEXT_SHRINK_PERCENTS;
use super::finish::{FinalizationResult, VerificationFinish};
use super::model::{class_remedy, request_failure_reason, stage_prefix, ModelCall, RequestIntent};
use super::state::{restored_baseline, DisplayRevisions, ToolCatalog};
use super::tool_call::OperationLedger;
use super::{
    ContextMemory, LivePolicy, PlanSource, RejectionReplay, RuntimeSnapshotSource, TurnRunner,
    TurnSession, TurnSnapshot,
};
use crate::brokers::{QuestionBroker, UnavailableBroker};
use crate::snapshot::{EffectiveRuntimeSnapshot, RuntimeInputs};
use crate::suffix;
use crate::{
    bounded, LoopConfig, LoopError, TurnControl, TurnReport, TurnRequest, REASON_DETAIL_LIMIT,
};
use crate::{idle, progress, readout, verify};
use pet_kernel::event::{EventEnvelope, FinishReason, IntentKind, Outcome, ReasonCode};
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
use tokio::time::Instant;

/// What the model rounds of a turn ended with.
enum RoundsOutcome {
    /// The model left the rounds with an answer. Only the verifier may call it done.
    Answered(String),
    CheckpointDone(String),
    /// The turn already ended: a cancel, a provider failure, or a budget terminal.
    Terminal(Box<TurnReport>),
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
             program in one argument string. This is the only retry this turn will make.",
            bounded(message, 400)
        ),
        1_024,
    )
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
            memory_persona: None,
            memory_workspace: None,
            context_memory: None,
        }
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
            let limits = runner.provider.model_limits().ok_or_else(|| {
                LoopError::Internal("restore requires declared model limits".into())
            })?;
            for (index, call) in calls.iter().enumerate() {
                if session.cancelled() {
                    // Calls the turn never reached remain explicit cancelled facts.
                    session.record_cancelled_calls(&calls[index..]).await?;
                    break;
                }
                session.run_tool_call(call).await?;
            }
            session
                .finish_delivered_unverified(
                    limits,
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
        let turn_id = request.identity.turn_id.clone().unwrap_or_default();
        let turn_suffix = suffix(&turn_id).to_string();
        let verification_id = format!("verification:{turn_suffix}");
        let identity = request.identity.clone();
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
            environment_line: None,
            environment_stale: true,
            turn_suffix,
            event_counter: 0,
            rounds: 0,
            model_calls: 0,
            display_revisions: DisplayRevisions::default(),
            last_request_id: None,
            tool_executions: 0,
            progress: progress::ProgressLedger::new(progress::ProgressLimits::default()),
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
            answered_requests: 0,
            last_request_max_tokens: 0,
            verification_id,
            verification_attempts: 0,
            verification_follow_ups: 0,
            empty_completions: 0,
            malformed_call_retries: 0,
            stream_idle_retries: 0,
            wrap_up_attempted: false,
            last_verdict: None,
            follow_up_blocked: None,
            finalization_refs: Vec::new(),
            pending_delivery: None,
            pending_cancel_resolution: None,
            terminal_commit: None,
            terminal_sealed: false,
            closing: None,
            verification_evidence_records: 0,
            turn_end_facts: None,
            provider_stop_unconfirmed: false,
            artifacts: Vec::new(),
            context: None,
            context_was_requested: false,
            baseline,
            baseline_kind,
            first_assembly: true,
            images: Vec::new(),
            read_media: Vec::new(),
            overflow_recoveries: 0,
            overflow_shrink_percent: 0,
            force_fold_next: false,
            rejected_calls: Vec::new(),
            rejection_replay: RejectionReplay::default(),
            memory,
            asked_questions: std::collections::BTreeMap::new(),
            question_wait_ms: 0,
            tool_catalog: ToolCatalog::Full,
            failures: readout::FailureLedger::new(),
        }
    }

    async fn budget_check(&mut self, limits: ModelLimits) -> Result<Option<TurnReport>, LoopError> {
        let Some((code, detail)) = self.spent_ceiling(limits) else {
            return Ok(None);
        };
        let ceiling = self.runner.config.budget.token_ceiling(limits);
        let report = self.budget_terminal(ceiling, code, detail).await?;
        Ok(Some(report))
    }

    // -- the drive -------------------------------------------------------

    async fn drive(&mut self) -> Result<TurnReport, LoopError> {
        // Resolved once per turn: a turn that has no declared window is refused
        // before it writes anything, not in the middle of the first request.
        let limits = self.model_limits()?;
        // The submission's attachments become facts about files here, once, before any
        // request: the check is about the workspace, and repeating it per round would let a
        // file change under a turn whose own record says what it sent (D4.5-A9).
        self.load_images();
        loop {
            let (answer, already_checked) = match self.run_model_rounds(limits).await? {
                RoundsOutcome::Terminal(report) => return Ok(*report),
                RoundsOutcome::Answered(answer) => (answer, false),
                RoundsOutcome::CheckpointDone(answer) => (answer, true),
            };
            // T2: the model wants to close, but its own child may still be working. One
            // bounded wait, and only then the delivery — a result that lands inside the
            // wait is carried by the next round, so the answer the user reads already knows
            // about it. Nothing is added after a terminal: a late result is an audit fact
            // and a task row, never a second sentence in the same delivery (§16.3).
            if self.await_finished_children().await {
                continue;
            }
            if self.runner.config.turn_checkpoints {
                if self.cancelled() {
                    return self.cancel_terminal().await;
                }
                if !already_checked
                    && self.checkpoint_allowed()
                    && self.spent_ceiling(limits).is_none()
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
                        if let Some(report) = self.budget_check(limits).await? {
                            return Ok(report);
                        }
                    }
                    match decision {
                        Checkpoint::ParentBudgetExhausted(error) => {
                            return self.finish_parent_budget_refusal(error, None).await;
                        }
                        Checkpoint::Continue => {
                            self.checkpoint_recovery = recovery;
                            continue;
                        }
                        Checkpoint::Done(_) => {}
                        Checkpoint::Blocked(reason) => {
                            if !self.control.steering.close_if_empty() {
                                self.checkpoint_recovery = recovery;
                                continue;
                            }
                            if let Some((code, _)) =
                                recovery.filter(|(_, before)| *before == self.progress.generation())
                            {
                                return self
                                    .budget_terminal(
                                        self.runner.config.budget.token_ceiling(limits),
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
                    continue;
                }
            }
            // Leaving the rounds with an answer: only independent verification may
            // turn this into `completed`. A verdict that did not pass is not
            // necessarily the end of the turn — the model gets the verifier's own
            // finding and another chance at it, in the same turn.
            for name in self.runner.tools.names() {
                let Some(tool) = self.runner.tools.get(&name) else {
                    continue;
                };
                let proposal = match tool.before_delivery(&self.identity).await {
                    Ok(proposal) => proposal,
                    Err(error) => {
                        return self.finish_inconclusive(None, Some(&error), &answer).await;
                    }
                };
                if let Some(draft) = proposal {
                    self.run_tool_call(&draft).await?;
                    // P1-13: the delivery-time operations are dispatches like any other, and
                    // they spend the same budget, so they report the same reading.
                    self.report_running_budget();
                    if self.cancelled() {
                        return self.cancel_terminal().await;
                    }
                    if self
                        .operations
                        .entries
                        .last()
                        .is_none_or(|entry| entry.outcome != Some(Outcome::Succeeded))
                    {
                        return self.finish_inconclusive(None,Some("parent delivery operation did not commit; resolve its tool result before verification"),&answer).await;
                    }
                }
            }
            match self.verify_and_finish(limits, &answer).await? {
                VerificationFinish::Terminal(report) => return Ok(*report),
                VerificationFinish::FollowUp => self.control.steering.reopen(),
            }
        }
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
            let admitted = self.admit_steering(false)?;
            if let Some(report) = self.budget_check(limits).await? {
                return Ok(RoundsOutcome::Terminal(Box::new(report)));
            }
            if self.checkpoint_allowed()
                && !admitted.is_empty()
                && self.progress.reading().triggered.is_some()
            {
                self.progress.acknowledge();
                self.checkpoint_recovery = None;
            }
            if let Some(code) = self.progress.reading().triggered {
                let ceiling = self.runner.config.budget.token_ceiling(limits);
                let mut detail = self.progress_detail();
                let generation = self.progress.generation();
                if self.checkpoint_allowed() {
                    if self
                        .checkpoint_recovery
                        .is_some_and(|(_, before)| before == generation)
                    {
                        detail = format!("stuck repeating work after the checkpoint found a recovery route; {detail}");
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
                                if let Some(report) = self.budget_check(limits).await? {
                                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                                }
                                if !self.control.steering.close_if_empty() {
                                    self.progress.acknowledge();
                                    continue;
                                }
                                self.last_answer = reason.clone();
                                return Ok(RoundsOutcome::CheckpointDone(reason));
                            }
                            Checkpoint::Blocked(reason) => {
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
                if let Some(report) = self.budget_check(limits).await? {
                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                }
                return Ok(RoundsOutcome::Terminal(Box::new(
                    self.budget_terminal(ceiling, code, detail).await?,
                )));
            }
            let context = self.build_context(limits).await?;
            // The one forced cut has been made by this assembly; everything after it follows
            // the ordinary rules.
            self.force_fold_next = false;
            let (messages, request_extra_tokens) = self.request_messages(&context, true);
            // Everything the request carries beyond the assembly — the image payload, a
            // placeholder, a replayed refusal — is charged here, so the ceiling below is decided
            // on the prompt this request really sends and the composition prices the same bytes.
            let prompt_tokens = context
                .estimated_tokens
                .saturating_add(request_extra_tokens);
            // Three wire decisions, each from a declared fact and never from a guess: tools
            // withheld only when a source said the model cannot call them, reasoning off only
            // when a source said it cannot think, images only when a source said they are
            // accepted (D4.5-A9).
            let (_, tool_calling, thinking) = self.capability_states();
            let deadline = self.request_deadline();
            let call = match self
                .model_call_with_recovery(
                    &context,
                    messages,
                    prompt_tokens,
                    !matches!(thinking, CapabilityState::Unsupported),
                    deadline,
                    RequestIntent::Round,
                    !matches!(tool_calling, CapabilityState::Unsupported),
                    &mut rejected_prompt,
                )
                .await
            {
                Ok(call) => call,
                // The recovery's declared shrinks are spent: this refuses before send and
                // settles the turn with a report, the same contract the old pre-check had.
                Err(LoopError::ContextOverflowRecovery(detail)) => {
                    let report = self.finish_context_overflow(detail).await?;
                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                }
                Err(error) => return Err(error),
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
                        let ceiling = self.runner.config.budget.token_ceiling(limits);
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
                    //   allowance) nothing was produced, so one bounded re-ask
                    //   replays nothing — the same shape the empty completion
                    //   gets, on the same gate;
                    // * mid-stream the user has already read the first half, and
                    //   a retry would repeat or contradict it. Never retried: the
                    //   turn ends honestly, with what streamed left in place.
                    let retryable_phase = matches!(
                        fact.phase,
                        idle::IdlePhase::BeforeFirstChunk | idle::IdlePhase::LongThinking
                    );
                    if retryable_phase
                        && fact.stopped_attempts.is_some()
                        && self.stream_idle_retry_allowed(limits)
                    {
                        self.stream_idle_retries += 1;
                        // P1-11: the first thing that went wrong on this turn, recorded
                        // where it happened — the re-ask may succeed, and a later
                        // failure must not claim the turn went wrong only at the end.
                        self.note_failure(
                            pet_kernel::event::REASON_STREAM_IDLE_TIMEOUT,
                            &format!("{}; one bounded re-ask was issued", fact.summary()),
                        );
                        self.control.display.diagnostic(
                            &self.identity,
                            "progress",
                            &format!("{}; asking once more", fact.summary()),
                        );
                        continue;
                    }
                    let retry_note = if retryable_phase && fact.stopped_attempts.is_none() {
                        "It was not re-asked: the previous provider attempt did not acknowledge stopping".to_string()
                    } else if retryable_phase {
                        self.stream_idle_retry_refusal(limits)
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
                    let report = self
                        .finish_failed(vec![ReasonCode::new(
                            pet_kernel::event::REASON_STREAM_IDLE_TIMEOUT,
                            Some(&detail),
                        )])
                        .await?;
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
                    // the problem — and only when the turn still has nothing to replay.
                    if error.class == ProviderErrorClass::MalformedToolCall {
                        if self.malformed_call_retry_allowed(limits) {
                            self.malformed_call_retries += 1;
                            // The first thing that went wrong on this turn, when it is:
                            // the retry may succeed, and a later failure must not be able to
                            // claim the turn went wrong only at the end (P1-11).
                            self.note_failure(
                                "provider_error",
                                &format!(
                                    "{} tool call's arguments were not valid JSON, so one \
                                     bounded retry was issued",
                                    stage_prefix(&error)
                                ),
                            );
                            self.control.display.diagnostic(
                                &self.identity,
                                "progress",
                                "a tool call's arguments were not valid JSON; asking once more \
                                 with a note that says so",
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
                                    ", one retry was already issued"
                                } else {
                                    ""
                                },
                                self.malformed_call_retry_refusal(limits)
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
                    let report = self
                        .finish_failed(vec![request_failure_reason(&error)])
                        .await?;
                    return Ok(RoundsOutcome::Terminal(Box::new(report)));
                }
                ModelCall::Answered(outcome) => {
                    // The request that carried any child results did go out and was
                    // answered, so the parent model has read them (§16.3 T2). Recorded
                    // here rather than at assembly time, so a request that failed or timed
                    // out can still carry the same block on the next attempt.
                    self.children_accepted();
                    self.record_model_message(&outcome).await?;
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
                    if outcome.finish_reason == FinishReason::Stop
                        && !outcome.text.trim().is_empty()
                    {
                        self.last_answer = outcome.text.clone();
                    }
                    // A resource trigger is checked before the answer is accepted: a
                    // turn that has spent its budget must not carry on as if it had
                    // not. What it ends as is decided by `budget_terminal` — a
                    // declared verification that passes still completes it, with the
                    // budget fact on the record.
                    if let Some(report) = self.budget_check(limits).await? {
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
                            for group in self.dispatch_groups(&outcome.tool_calls) {
                                if group.end - group.start > 1 {
                                    self.run_tool_batch(&outcome.tool_calls[group.clone()])
                                        .await?;
                                } else {
                                    self.run_tool_call(&outcome.tool_calls[group.start]).await?;
                                }
                                // P1-13: one reading per dispatched step, which is the
                                // granularity a "still running, N of M" display needs —
                                // a tool step is what makes a turn look busy, and it is the
                                // only step whose completion the user can watch. A batch of
                                // read-only calls is one step; each of its calls still wrote
                                // its own records above.
                                self.report_running_budget();
                                if self.cancelled() {
                                    // The calls after this group were asked for in the same
                                    // reply and never reached: without a record each the
                                    // turn drops them silently, and the store reports a
                                    // reply that asked for less than it did.
                                    self.record_cancelled_calls(&outcome.tool_calls[group.end..])
                                        .await?;
                                    return Ok(RoundsOutcome::Terminal(Box::new(
                                        self.cancel_terminal().await?,
                                    )));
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
                                if self.empty_completion_retry_allowed(limits) {
                                    self.empty_completions += 1;
                                    // P1-11: whatever ends this turn later, the turn first
                                    // went wrong here, and the terminal has to be able to
                                    // say so — the closing branch only knows its own code.
                                    self.note_failure(
                                        "empty_response",
                                        &format!(
                                            "the provider completed with no text, no reasoning \
                                             and no tool call on request {}; one bounded retry \
                                             was issued",
                                            self.model_calls
                                        ),
                                    );
                                    self.control.display.diagnostic(
                                        &self.identity,
                                        "progress",
                                        "the provider returned an empty completion; asking once more",
                                    );
                                    continue;
                                }
                                let detail = bounded(
                                    &format!(
                                        "the provider completed with no text, no reasoning and no \
                                         tool call after {} request(s){}; {}",
                                        self.model_calls,
                                        if self.empty_completions > 0 {
                                            " (one retry was already issued)"
                                        } else {
                                            ""
                                        },
                                        self.empty_completion_retry_refusal(limits)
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
                                continue;
                            }
                            self.last_answer = outcome.text.clone();
                            return Ok(RoundsOutcome::Answered(outcome.text));
                        }
                        FinishReason::Length => {
                            // P1-11: the output ceiling is what went wrong first. The
                            // bounded finalization that follows decides how this turn ends —
                            // and without this line a timed-out continuation reported
                            // `[finalization_timeout, length_limit_exhausted]`, which reads
                            // as "the turn failed at finalization" and buries the cause.
                            self.note_failure(
                                "length_limit_exhausted",
                                "the provider stopped at the output ceiling, so the one bounded \
                                 finalization attempt followed",
                            );
                            match self.finalize_length(&outcome).await? {
                                FinalizationResult::Recovered(text) => {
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
        let (admitted, events_written) = crate::recovery::flush_steering(
            self.store(),
            &self.identity,
            self.control.steering.as_ref(),
            self.control.display.as_ref(),
            close,
        )?;
        self.events_written += events_written;
        Ok(admitted)
    }

    pub(super) async fn admit_user_intent(
        &mut self,
        original_user_text: Option<&str>,
    ) -> Result<EventEnvelope, LoopError> {
        let content = self.request.content.clone();
        let content_ref = self.store().put_blob(content.as_bytes())?;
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
        if let Some((source, text)) = &self.application_source {
            payload["applicationSource"] = source.clone();
            let mut reference = self.store().put_blob(text.as_bytes())?;
            reference.preview = None;
            payload["committedTextRef"] = json!(reference);
        }
        if let Some(text) = original_user_text {
            let mut reference = self.store().put_blob(text.as_bytes())?;
            reference.preview = None;
            payload["userTextRef"] = json!(reference);
            payload["userTextVersion"] = json!(1);
            if !self.snapshot.workspace_id.is_empty() {
                payload["workspaceId"] = json!(self.snapshot.workspace_id);
            }
            payload["personaId"] =
                json!(self.runner.memory_persona.as_deref().unwrap_or("assistant"));
        }
        self.emit_intent(payload)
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
