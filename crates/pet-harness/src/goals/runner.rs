use std::panic::AssertUnwindSafe;
use std::sync::Arc;

use futures_util::FutureExt;
use pet_kernel::ports::{
    BoxFut, Provider, ProviderError, ProviderErrorClass, ProviderOutcome, ProviderRequest,
    ProviderSink,
};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{SharedSteering, TurnControl};
use serde_json::json;
use tokio::sync::oneshot;

/// What this goal window's turn learned that the last one did not (F3B C2, §14.3).
///
/// The old digest was `sha256(answer + workspace digest)`, and that is blind to the one thing a
/// goal's turns increasingly produce: a child task's result. A detached child finishing between
/// two turns changed nothing the digest looked at, so the fold saw "no new facts" and answered a
/// pending replan with **Pause** — "the work produced results, the goal says nothing happened".
///
/// The coordinates of every result in this conversation are part of the digest now: a new result
/// (or a new revision of one) changes the set, and a window with no new result keeps the set —
/// and therefore the digest — identical. Summaries are deliberately **not** hashed: two results
/// with the same `taskId@revision` are the same result, and a summary is prose that must not
/// decide a goal's verdict.
pub fn goal_facts_digest(
    store: &pet_store::Store,
    identity: &Identity,
    answer: &str,
    workspace_digest: &str,
) -> String {
    let mut lines: Vec<String> = store
        .task_results_in_scope(&identity.session_id, &identity.branch_id)
        .unwrap_or_default()
        .into_iter()
        .map(|row| {
            format!(
                "{}@{}:{}:{}",
                row.task_id, row.result_revision, row.kind, row.recorded_at
            )
        })
        .collect();
    lines.sort();
    pet_kernel::canonical::sha256_digest(
        format!("{answer}:{workspace_digest}:{}", lines.join(",")).as_bytes(),
    )
}
use super::{GoalDecision, GoalRecord, GoalService, GoalStatus, TurnObservation};
use crate::Harness;

/// Did a question this turn put to a person reach nobody?
///
/// The answer is the loop's own durable record, not a guess about who is watching: the loop
/// writes `question_pending` before it waits and `question_answered` with
/// `unavailable` / `expired` when no answer came back — including the case where nobody was
/// attendable at all, which is why counting broker replies would miss it.
///
/// A goal that needed a person and got none must park (`waiting_user`) instead of quietly
/// continuing on the model's declared default: the default is what keeps a *turn* from
/// hanging, not permission for a *goal* to decide a person's question for them.
pub(super) fn nobody_answered(store: &pet_store::Store, identity: &Identity, turn_id: &str) -> u64 {
    let events = match store.read_recent_events(&identity.session_id, &identity.branch_id, 2_000) {
        Ok(events) => events,
        Err(_) => return 0,
    };
    events
        .iter()
        .filter(|event| {
            event.category == pet_kernel::event::Category::QuestionAnswered
                && event.identity.turn_id.as_deref() == Some(turn_id)
                && matches!(
                    event.payload["status"].as_str(),
                    Some("unavailable") | Some("expired")
                )
        })
        .count() as u64
}

/// Does this answer *claim* completion? Recorded, never trusted (§16.4 rule ⑦).
///
/// The structured fact is evidence: [`GoalRecord::finish_turn`] only completes on
/// acceptance coverage. This function exists for the other, weaker fact — "the model says
/// it is done" — and that claim must not be manufactured out of its negation. A token
/// match alone would read "not done yet" as a completion proposal, which is exactly the
/// false audit the goal card then shows to a person.
pub(crate) fn proposes_completion(answer: &str) -> bool {
    let mut start = 0;
    for (index, character) in answer.char_indices() {
        if matches!(
            character,
            '.' | '!' | '?' | '。' | '！' | '？' | '\n' | ';' | '；'
        ) {
            if claims_completion_in(&answer[start..index + character.len_utf8()]) {
                return true;
            }
            start = index + character.len_utf8();
        }
    }
    claims_completion_in(&answer[start..])
}

fn claims_completion_in(sentence: &str) -> bool {
    let sentence = sentence.trim();
    if sentence.is_empty() {
        return false;
    }
    // A question is a request for an answer, not a claim about the work.
    if sentence.ends_with('?') || sentence.ends_with('？') {
        return false;
    }
    if claims_completion_english(sentence) {
        return true;
    }
    claims_completion_chinese(sentence)
}

fn claims_completion_english(sentence: &str) -> bool {
    const NEGATIONS: &[&str] = &[
        "not",
        "no",
        "never",
        "none",
        "nor",
        "without",
        "cannot",
        "can't",
        "won't",
        "wouldn't",
        "shouldn't",
        "couldn't",
        "isn't",
        "aren't",
        "wasn't",
        "weren't",
        "don't",
        "doesn't",
        "didn't",
        "hasn't",
        "haven't",
        "hadn't",
        "unable",
        "yet",
        "almost",
        "nearly",
        "partly",
        "partially",
        "half",
        "mostly",
        "will",
        "would",
        "should",
        "could",
        "may",
        "might",
        "must",
        "until",
        "before",
        "unless",
        "when",
        "if",
        "once",
        "still",
    ];
    let lowered = sentence.to_lowercase();
    let tokens: Vec<&str> = lowered
        .split(|character: char| {
            !(character.is_alphanumeric() || character == '\'' || character == '’')
        })
        .filter(|token| !token.is_empty())
        .collect();
    for (index, token) in tokens.iter().enumerate() {
        let claims = matches!(*token, "done" | "completed" | "finished" | "complete");
        if !claims {
            continue;
        }
        // `complete` is also an adjective ("the complete report"); accept it only where it
        // reads as a state of the work.
        if *token == "complete"
            && !tokens.get(index.wrapping_sub(1)).is_some_and(|previous| {
                matches!(
                    *previous,
                    "is" | "are" | "am" | "was" | "were" | "now" | "all" | "fully" | "completely"
                )
            })
        {
            continue;
        }
        let from = index.saturating_sub(6);
        if tokens[from..index]
            .iter()
            .any(|word| NEGATIONS.contains(word))
        {
            continue;
        }
        return true;
    }
    false
}

fn claims_completion_chinese(sentence: &str) -> bool {
    const COMPLETIONS: &[&str] = &["完成", "做完", "搞定", "结束"];
    const NEGATIONS: &[&str] = &[
        "未",
        "没",
        "没有",
        "尚未",
        "还没",
        "未曾",
        "未能",
        "不能",
        "无法",
        "不到",
        "不了",
        "不成",
        "差点",
        "差一点",
        "将近",
        "即将",
        "将要",
        "快要",
        "如果",
        "一旦",
        "直到",
        "直到全部",
        "基本",
        "大体",
        "部分",
        "一半",
        "过半",
        "大半",
        "计划",
        "打算",
        "想要",
        "需要",
        "要",
    ];
    const SUFFIX_NEGATIONS: &[&str] = &["不了", "不成", "一半", "部分", "过半", "大半", "吗", "么"];
    let characters: Vec<char> = sentence.chars().collect();
    for completion in COMPLETIONS {
        let needle: Vec<char> = completion.chars().collect();
        if needle.is_empty() || characters.len() < needle.len() {
            continue;
        }
        for start in 0..=characters.len() - needle.len() {
            if characters[start..start + needle.len()] != needle[..] {
                continue;
            }
            let from = start.saturating_sub(6);
            let prefix: String = characters[from..start].iter().collect();
            if NEGATIONS.iter().any(|negation| prefix.contains(negation)) {
                continue;
            }
            let suffix: String = characters[start + needle.len()..].iter().take(4).collect();
            if SUFFIX_NEGATIONS
                .iter()
                .any(|negation| suffix.contains(negation))
            {
                continue;
            }
            return true;
        }
    }
    false
}

pub(crate) struct GoalProvider {
    pub inner: Arc<dyn Provider>,
    pub store: pet_store::Store,
    pub goal_id: String,
}

impl Provider for GoalProvider {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }
    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }
    fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
        self.inner.model_limits()
    }
    fn model_capabilities(&self) -> Option<pet_kernel::ports::ModelCapabilities> {
        self.inner.model_capabilities()
    }
    fn dispatch_accounting(&self) -> pet_kernel::ports::DispatchAccounting {
        self.inner.dispatch_accounting()
    }
    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.gated_stream(request, sink, cancel, false)
    }

    fn stream_parent_wrap_up<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.gated_stream(request, sink, cancel, true)
    }
}

impl GoalProvider {
    fn gated_stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
        wrap_up: bool,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            let service = GoalService::new(self.store.clone());
            let (revision, mut goal) = service
                .read(&self.goal_id)
                .map_err(rejected)?
                .ok_or_else(|| rejected("unknown goal"))?;
            if goal.status != GoalStatus::Active
                || goal
                    .budget
                    .max_work_requests
                    .is_some_and(|max| goal.budget_spent.work_requests >= max)
                || goal
                    .budget
                    .max_active_ms
                    .is_some_and(|max| goal.budget_spent.active_ms >= max)
            {
                return Err(rejected("goal request or active-time budget exhausted"));
            }
            goal.budget_spent.work_requests += 1;
            let mutation = format!("goal-request:{}:{}", self.goal_id, revision);
            service
                .save(goal, Some(revision), &mutation)
                .map_err(rejected)?;
            if wrap_up {
                self.inner
                    .stream_parent_wrap_up(request, sink, cancel)
                    .await
            } else {
                self.inner.stream(request, sink, cancel).await
            }
        })
    }
}

fn rejected(message: impl Into<String>) -> ProviderError {
    ProviderError::new(ProviderErrorClass::RequestRejected, message)
}

impl Harness {
    pub async fn run_goal(
        &self,
        goal_id: &str,
        identity: Identity,
        cancel: CancelToken,
    ) -> Result<GoalRecord, String> {
        self.run_goal_inner(goal_id, identity, cancel, None, None)
            .await
    }

    /// One scheduler window's continuation, delivered **at most once**.
    ///
    /// The clock is the product's (`pet/scheduler` — one QTimer for the whole app), so this is
    /// the receiving side of that clock, not a second one: it never polls, it is called, and the
    /// window key it is given is what makes a repeated delivery harmless. The same key twice —
    /// the app restarted between them, or a retry crossed a slow reply — finds the acceptance
    /// already recorded in `pet-store` and returns without buying a turn. Nothing is replayed,
    /// which is the property a "catch up on missed windows" loop must not be able to violate.
    ///
    /// A *different* window key is a different delivery: that is what lets a real schedule
    /// advance while a stale replay is dropped.
    pub async fn submit_goal_window(
        &self,
        goal_id: &str,
        window_key: &str,
        identity: Identity,
        cancel: CancelToken,
    ) -> Result<GoalRecord, String> {
        if window_key.trim().is_empty()
            || window_key.len() > 128
            || !window_key
                .chars()
                .all(|character| character.is_ascii_alphanumeric() || "-_:.".contains(character))
        {
            return Err("a scheduler window key must be a short stable token".into());
        }
        self.run_goal_inner(goal_id, identity, cancel, Some(window_key), None)
            .await
    }

    pub(super) async fn admit_goal_window(
        &self,
        goal_id: String,
        window: String,
        identity: Identity,
    ) -> Result<GoalStatus, String> {
        let (admitted, receipt) = oneshot::channel();
        let harness = self.clone();
        let run = tokio::spawn(async move {
            let result = harness
                .run_goal_inner(
                    &goal_id,
                    identity,
                    CancelToken::new(),
                    Some(&window),
                    Some(admitted),
                )
                .await;
            if let Err(reason) = &result {
                eprintln!("goal window {goal_id}/{window}: {reason}");
            }
            (window, result)
        });
        if let Ok(status) = receipt.await {
            return Ok(status);
        }
        let (window, result) = run.await.map_err(|error| error.to_string())?;
        let record = result?;
        if record.delivered_windows.contains(&window) {
            Ok(record.status)
        } else {
            Err("window_not_accepted".into())
        }
    }

    async fn run_goal_inner(
        &self,
        goal_id: &str,
        identity: Identity,
        cancel: CancelToken,
        window: Option<&str>,
        mut admitted: Option<oneshot::Sender<GoalStatus>>,
    ) -> Result<GoalRecord, String> {
        let _goal_claim = self.inner.goal_claims.take(goal_id)?;
        let service = self.goal_service();
        let (_, initial) = service.read(goal_id)?.ok_or("unknown goal")?;
        if initial.workspace_id != self.config().workspace_id
            || identity.profile_id != self.config().profile_id
            || identity.backend_id != self.config().backend_id
        {
            return Err("goal workspace or identity does not match this harness".into());
        }
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        if self
            .inner
            .settlement
            .branch(&key)
            .current()
            .is_some_and(|turn| !turn.takeable())
        {
            return Err("a turn already owns this session/branch".into());
        }
        let mut window_pending = window;
        let mut claim: Option<crate::RunningTurnGuard> = None;
        loop {
            let (version, mut goal) = service.read(goal_id)?.ok_or("unknown goal")?;
            // A window replay is answered before the status gate: "this delivery already
            // happened" is true whether the goal went on to pause, block or complete, and a
            // replay must not be able to start a stopped goal again.
            if let Some(window) = window_pending {
                if goal.delivered_windows.iter().any(|seen| seen == window) {
                    goal.next_action =
                        "this window was already accepted; nothing was replayed".into();
                    return Ok(goal);
                }
            }
            if goal.status != GoalStatus::Active {
                return Ok(goal);
            }
            if cancel.is_cancelled() {
                goal.status = GoalStatus::Cancelled;
                goal.last_decision = GoalDecision::Cancelled;
                goal.next_action = "cancelled by user".into();
                service.save(
                    goal.clone(),
                    Some(version),
                    &format!("goal-cancel:{goal_id}:{version}"),
                )?;
                return Ok(goal);
            }
            if goal.exhausted() {
                goal.status = GoalStatus::Paused;
                goal.last_decision = GoalDecision::Pause;
                goal.next_action =
                    "budget exceeded; resume with a larger budget to keep this goal's evidence"
                        .into();
                service.save(
                    goal.clone(),
                    Some(version),
                    &format!("goal-budget:{goal_id}:{version}"),
                )?;
                return Ok(goal);
            }
            let attempt = goal.consumed_turns.len() as u64 + 1;
            // A scheduler delivery names its own submission: the window key *is* the identity of
            // that delivery, so the store's existing acceptance dedupe is what makes a replay
            // free. Turns after the delivered one fall back to the per-attempt id.
            let submission = match window_pending {
                Some(window) => {
                    format!("submission:goal-window-{}-{window}", crate::suffix(goal_id))
                }
                _ => format!("submission:goal-{}-{attempt}", crate::suffix(goal_id)),
            };
            // Before the **first** turn of this invocation only: is the work already proven, or
            // is there nothing left that a turn could change? A crash between writing evidence
            // and writing the status leaves a goal that looks unfinished and is not, and a goal
            // whose remainder is a person's attestation must not buy a turn to ask again.
            //
            // Later iterations do not repeat the walk: the turn just finished judged the same
            // evidence, and a turn that had completed it would have left the loop already.
            if claim.is_none() {
                let state = service.workspace_state(&self.config().workspace)?;
                if goal.covered_on_resume(&state.digest) {
                    let sentence = goal.covered_sentence();
                    goal.status = GoalStatus::Completed;
                    goal.last_decision = GoalDecision::Complete;
                    goal.uncovered.clear();
                    goal.next_action = sentence;
                    if let Some(note) = state.scope_note() {
                        goal.next_action.push_str(&format!("; {note}"));
                    }
                    service.save(
                        goal.clone(),
                        Some(version),
                        &format!("goal-resume-covered:{goal_id}:{version}"),
                    )?;
                    return Ok(goal);
                }
                // Nothing left that a turn could change (no required criterion, a deterministic
                // red finding no required criterion names, or only attested manual work): settle
                // instead of buying the same answer again.
                let uncovered = goal.acceptance.uncovered(&goal.evidence, goal.revision);
                if let Some((status, decision, next_action)) = goal.settled_verdict(&uncovered) {
                    goal.status = status;
                    goal.last_decision = decision;
                    goal.next_action = next_action;
                    service.save(
                        goal.clone(),
                        Some(version),
                        &format!("goal-settled:{goal_id}:{version}"),
                    )?;
                    return Ok(goal);
                }
            }
            let backoff_ms = if attempt > 1 {
                100_u64
                    .saturating_mul(1_u64 << (attempt - 2).min(6))
                    .min(5_000)
            } else {
                0
            };
            let not_before_ms = (pet_kernel::time::now_epoch_millis().min(u128::from(u64::MAX))
                as u64)
                .saturating_add(backoff_ms);
            if backoff_ms > 0 {
                tokio::select! {
                    _ = tokio::time::sleep(std::time::Duration::from_millis(backoff_ms)) => {}
                    _ = cancel.cancelled() => { continue; }
                }
                let (current_version, current) = service.read(goal_id)?.ok_or("unknown goal")?;
                if current_version != version || current.status != GoalStatus::Active {
                    continue;
                }
            }
            let turn_id = format!("turn:goal-{}-{attempt}", crate::suffix(goal_id));
            let target = identity.clone().with_turn(&turn_id);
            let payload = json!({"text":format!("Goal: {}\nAcceptance: {}\nNext action: {}\nPrevious turn: {:?}\nA DONE statement is only a completion proposal.", goal.objective,
                serde_json::to_string(&goal.acceptance).map_err(|error| error.to_string())?, goal.next_action, goal.last_turn_id)});
            let remaining_ms = goal
                .budget
                .max_active_ms
                .map(|max| max.saturating_sub(goal.budget_spent.active_ms));
            let mut request = self.turn_request(&target, &submission, &payload)?;
            let steering = Arc::new(SharedSteering::new());
            {
                let mut running = self.inner.settlement.branch(&key);
                if running.current().is_some_and(|turn| {
                    !turn.takeable()
                        && !claim.as_ref().is_some_and(|owner| {
                            owner.turn_id == turn.active.turn_id
                                && !turn.active()
                                && !turn.pending()
                        })
                }) {
                    return Err("a turn already owns this session/branch".into());
                }
                let dedup = pet_kernel::DedupKey::from_identity(&target, &submission);
                match self
                    .store()
                    .accept_submission(
                        &dedup,
                        &payload,
                        &pet_store::derive_receipt_id(&dedup),
                        None,
                    )
                    .map_err(|error| error.to_string())?
                {
                    pet_kernel::AcceptOutcome::New(receipt) => {
                        request.receipt = receipt;
                        if let Some(window) = window_pending.take() {
                            goal.delivered_windows.push(window.to_string());
                        }
                        // Every accepted turn is a goal work turn — the model-created goal's
                        // first hop included. It is reserved here, before the turn runs, and
                        // recorded in `continuation_attempts` so the fold cannot count it a
                        // second time. A duplicate submission returns below without reaching
                        // this line, which is the replay gate.
                        goal.budget_spent.continuations =
                            goal.budget_spent.continuations.saturating_add(1);
                        goal.continuation_attempts
                            .push(super::fold::ContinuationAttempt {
                                turn_id: turn_id.clone(),
                                backoff_ms,
                                not_before_ms,
                                started_at_ms: pet_kernel::time::now_epoch_millis()
                                    .min(u128::from(u64::MAX))
                                    as u64,
                            });
                        // The reservation and the turn row commit together, exactly like
                        // the page's continuation path: the runner's later
                        // `record_turn_start` is then an idempotent no-op, and a crash
                        // cannot leave a paid attempt with no turn to settle.
                        service.save_with_turn_start(
                            goal,
                            Some(version),
                            &format!("goal-start:{goal_id}:{turn_id}"),
                            &turn_id,
                            &target.session_id,
                            &target.branch_id,
                            Some(submission.as_str()),
                        )?;
                    }
                    pet_kernel::AcceptOutcome::Duplicate(_) if window.is_some() => {
                        // "Already delivered" is the normal answer to a replay, not a fault: the
                        // scheduler asked for this window before, the store says so, and the goal
                        // keeps whatever state that delivery left it in.
                        goal.next_action =
                            "this window was already accepted; nothing was replayed".into();
                        return Ok(goal);
                    }
                    pet_kernel::AcceptOutcome::Duplicate(_) => {
                        goal.status = GoalStatus::Blocked;
                        goal.next_action =
                            "inspect the accepted turn before resuming; no automatic replay".into();
                        service.save(
                            goal.clone(),
                            Some(version),
                            &format!("goal-recovery:{goal_id}:{version}"),
                        )?;
                        return Ok(goal);
                    }
                    pet_kernel::AcceptOutcome::Conflict { .. } => {
                        return Err("goal submission conflict".into());
                    }
                }
                let mut attempt = crate::RunningTurn::new(
                    turn_id.clone(),
                    cancel.clone(),
                    Some(steering.clone()),
                    Some(dedup),
                );
                attempt.goal_held = true;
                running.install(attempt);
            }
            if let Some(owner) = &mut claim {
                owner.turn_id.clone_from(&turn_id);
            } else {
                claim = Some(crate::RunningTurnGuard {
                    harness: self.clone(),
                    key: key.clone(),
                    turn_id: turn_id.clone(),
                });
            }
            if let Some(admitted) = admitted.take() {
                let _ = admitted.send(GoalStatus::Active);
            }
            let runner = self.goal_runner(&target, goal_id, remaining_ms);
            let runner = match runner {
                Ok(runner) => runner,
                Err(error) => {
                    crate::Settlement::finish_settlement_late(self.clone(), &target, error.clone());
                    return Err(error);
                }
            };
            let commit = self.inner.settlement.commit_port(&target);
            let report = AssertUnwindSafe(runner.run_turn_with_commit(
                request,
                TurnControl {
                    cancel: cancel.clone(),
                    display: Arc::new(crate::FanoutDisplay {
                        harness: self.clone(),
                        goal_attempt: true,
                    }),
                    approvals: self.workflow_broker(),
                    steering,
                },
                None,
                None,
                Some(&commit),
            ))
            .catch_unwind()
            .await;
            self.inner.tasks.end_turn(&crate::task_pool_key(&target));
            let report = match report {
                Ok(Ok(report)) => report,
                result => {
                    let (cause, detail) = match result {
                        Ok(Err(error)) => (
                            pet_loop::recovery::SettlementCause::StoreBusy,
                            error.to_string(),
                        ),
                        Err(_) => (
                            pet_loop::recovery::SettlementCause::RunnerPanicked,
                            "goal attempt panicked".into(),
                        ),
                        Ok(Ok(_)) => unreachable!(),
                    };
                    crate::Settlement::finish_interrupted(
                        self.clone(),
                        &target,
                        cause,
                        true,
                        detail.clone(),
                    );
                    return Err(detail);
                }
            };
            // The goal's children and its own bounded maintenance finish before returning the
            // attempt so no detached job keeps the store lease alive.
            let _ = self.store().prune();
            if cancel.is_cancelled()
                || report.terminal_state == pet_kernel::event::TerminalState::Cancelled
                || !report.execution_quiescent
                || report.side_effect_unknown
            {
                let (revision, mut stopped) = service.read(goal_id)?.ok_or("unknown goal")?;
                if stopped.status != GoalStatus::Active {
                    return Ok(stopped);
                }
                stopped.budget_spent.active_ms = stopped
                    .budget_spent
                    .active_ms
                    .saturating_add(report.active_ms);
                stopped.last_turn_id = Some(turn_id.clone());
                stopped.consumed_turns.push(turn_id.clone());
                stopped.status = if cancel.is_cancelled() {
                    GoalStatus::Cancelled
                } else {
                    GoalStatus::Blocked
                };
                stopped.last_decision = if cancel.is_cancelled() {
                    GoalDecision::Cancelled
                } else {
                    GoalDecision::Blocked
                };
                stopped.next_action = if cancel.is_cancelled() {
                    "cancelled by user"
                } else {
                    "reconcile unknown or nonquiescent execution"
                }
                .into();
                service.save(
                    stopped.clone(),
                    Some(revision),
                    &format!("goal-stopped:{goal_id}:{turn_id}"),
                )?;
                return Ok(stopped);
            }
            // One walk for this instant, handed to the judgement below: re-walking here would
            // measure a second, later tree and call any difference "the acceptance changed it".
            let state = service.workspace_state(&self.config().workspace)?;
            let digest = state.digest.clone();
            let waiting_user = nobody_answered(self.store(), &target, &turn_id) > 0;
            let observation = TurnObservation {
                turn_id,
                attempt,
                workspace_digest: digest.clone(),
                action_digest: pet_kernel::canonical::sha256_digest(report.answer.as_bytes()),
                artifact_digest: digest.clone(),
                // The child results of this conversation are part of "did anything new
                // happen" (F3B C2): a detached child that finished between two turns is
                // progress, even when the parent's own answer and the workspace are unchanged.
                // `target` is this turn's identity, so the scope is this conversation's own.
                new_facts_digest: goal_facts_digest(self.store(), &target, &report.answer, &digest),
                work_requests: 0,
                active_ms: report.active_ms,
                waiting_user,
                blocked: !report.execution_quiescent || report.side_effect_unknown,
                model_done: proposes_completion(&report.answer),
                evidence: vec![],
            };
            let review = super::review::requests(self.store(), &target, &report)?
                .remove(goal_id)
                .map(|criterion_revision| super::review::ReviewRequest {
                    criterion_revision,
                    count_turn: true,
                });
            match service
                .judge_observation(
                    goal_id,
                    observation,
                    &self.config().workspace,
                    &target,
                    Some(&digest),
                    None,
                    review,
                )
                .await
            {
                Ok(result) if result.status == GoalStatus::Active => {}
                Ok(result) => return Ok(result),
                Err(reason) => {
                    let (_, current) = service.read(goal_id)?.ok_or("unknown goal")?;
                    if current.status != GoalStatus::Active {
                        return Ok(current);
                    }
                    return Err(reason);
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::proposes_completion;

    #[test]
    fn completion_is_claimed_by_a_plain_done() {
        for answer in [
            "DONE",
            "Done.",
            "done!",
            "I have completed the report.",
            "The task is complete.",
            "This is finished.",
            "任务已完成。",
            "做完了。",
        ] {
            assert!(proposes_completion(answer), "{answer:?} claims completion");
        }
    }

    #[test]
    fn negation_and_future_are_not_completion_claims() {
        for answer in [
            "not done yet",
            "This is not done.",
            "I have not finished.",
            "It is not complete.",
            "cannot be done",
            "almost done",
            "nearly finished",
            "I will finish it tomorrow.",
            "We should be done after the tests.",
            "Keep working until done.",
            "still working, not done",
            "未完成。",
            "还没有完成。",
            "尚未做完。",
            "没搞定。",
            "完成不了。",
            "不能完成。",
            "只完成了一半。",
            "即将完成。",
            "打算完成。",
            "完成了吗？",
        ] {
            assert!(
                !proposes_completion(answer),
                "{answer:?} is not a completion claim"
            );
        }
    }
}
