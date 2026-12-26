use serde::{Deserialize, Serialize};

use super::acceptance::{AcceptanceSpec, Evidence, Independence};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GoalStatus {
    Active,
    Paused,
    WaitingUser,
    WaitingReview,
    Blocked,
    Completed,
    Cancelled,
}

/// What the last finished turn decided to do next (§16.4「fold 与推进」).
///
/// A typed decision rather than the `nextAction` sentence: the product card, the scheduler and
/// the runner all have to answer "continue, or stop and say why", and three readers of a prose
/// string is three readers guessing at the same wording.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GoalDecision {
    /// Another turn is worth spending: new facts, budget left, acceptance not covered.
    Continue,
    /// Two rounds looked identical: one replanning turn, and only one.
    Replan,
    /// A question reached nobody. Only a person can move this goal now.
    AskUser,
    /// Stopped on purpose — an exhausted budget, or replanning that produced nothing new.
    Pause,
    /// Every `required` criterion has fresh evidence. The *only* way to get here.
    Complete,
    /// Execution did not come to rest, or its side effects are unknown.
    Blocked,
    /// The user cancelled.
    Cancelled,
}

impl GoalDecision {
    pub fn as_str(self) -> &'static str {
        match self {
            GoalDecision::Continue => "continue",
            GoalDecision::Replan => "replan",
            GoalDecision::AskUser => "ask_user",
            GoalDecision::Pause => "pause",
            GoalDecision::Complete => "complete",
            GoalDecision::Blocked => "blocked",
            GoalDecision::Cancelled => "cancelled",
        }
    }

    /// True when the goal will not move again without somebody else acting.
    pub fn is_terminal(self) -> bool {
        matches!(
            self,
            GoalDecision::Pause
                | GoalDecision::Complete
                | GoalDecision::Blocked
                | GoalDecision::Cancelled
                | GoalDecision::AskUser
        )
    }
}

/// A goal's optional ceilings. `None` is not a missing field: it is the product's
/// ordinary state — no limit was stated, so the goal continues while its turns make
/// progress. Only a person's explicit number becomes a ceiling, and every ceiling can be
/// raised again without discarding the goal's evidence.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct GoalBudget {
    /// How many **goal work turns** may be bought.
    ///
    /// A goal work turn is every turn that does the goal's work: the model-created goal's
    /// first automatic hop, the first continuation the page submits, and every later one. The
    /// ordinary discussion turn that created the goal is not one of them — it is not a goal
    /// turn at all. `Some(0)` therefore buys none and needs a larger budget; `None` is
    /// unlimited.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_continuations: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_work_requests: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_active_ms: Option<u64>,
    /// Explicit ceiling on the total number of goal turns folded for this goal.
    ///
    /// Unstated (`None`) is the ordinary state: no cumulative turn cap is invented, and the
    /// goal stops only on stagnation (the same state/evidence digest repeated), a settled
    /// verdict, or a ceiling a person actually stated. When set, even a goal making progress
    /// every turn pauses once this many turns have finished.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_turns: Option<u64>,
    /// How many consecutive repeated states pause a goal. `None` uses
    /// [`DEFAULT_STAGNATION_TURNS`]; a configured value is persisted with the goal so the
    /// fold and the automatic continuation path read the same policy.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stagnation_repeats: Option<u64>,
}

impl GoalBudget {
    /// True when a person stated at least one ceiling.
    pub fn has_explicit_limit(&self) -> bool {
        self.max_continuations.is_some()
            || self.max_work_requests.is_some()
            || self.max_active_ms.is_some()
            || self.max_turns.is_some()
    }

    /// Refuse ceilings that cannot mean anything: a request or active-time cap of zero
    /// makes the goal unable to run at all. A zero continuation cap is meaningful — it buys
    /// no goal work turn, which is exactly what it says.
    pub fn validate(&self) -> Result<(), String> {
        if self.max_work_requests == Some(0) || self.max_active_ms == Some(0) {
            return Err("goal work-request and active-time budgets must be positive".into());
        }
        if self.stagnation_repeats == Some(0) {
            return Err("goal stagnation repeats must be positive".into());
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SpentBudget {
    pub continuations: u64,
    pub work_requests: u64,
    pub active_ms: u64,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ContinuationAttempt {
    pub turn_id: String,
    pub backoff_ms: u64,
    pub not_before_ms: u64,
    pub started_at_ms: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GoalCreator {
    User,
    Model,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct GoalRecord {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub created_by: Option<GoalCreator>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub basis: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub basis_event_id: Option<String>,
    /// The sentence kept **beside** the goal, shown as the card's subtitle.
    ///
    /// `objective` is the one field the card, the continuation prompt, every judgement and
    /// the live block read. The other sentence a model supplies — its declared `objective`
    /// or the audited `basis`, whichever was not chosen as that field — is kept here, so a
    /// caller that stated the goal precisely and grounded it with a pointer keeps both.
    /// Absent when the two sentences are the same, so the card is not told the same thing
    /// twice.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub objective_label: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub model_update_note: Option<String>,
    #[serde(default)]
    pub continuation_attempts: Vec<ContinuationAttempt>,
    pub goal_id: String,
    pub objective: String,
    pub acceptance: AcceptanceSpec,
    pub workspace_id: String,
    pub config_ref: String,
    pub status: GoalStatus,
    pub budget_spent: SpentBudget,
    pub next_action: String,
    pub last_turn_id: Option<String>,
    pub revision: u64,
    pub budget: GoalBudget,
    pub evidence: Vec<Evidence>,
    pub last_action_digest: Option<String>,
    pub last_artifact_digest: Option<String>,
    pub last_facts_digest: Option<String>,
    pub replan_pending: bool,
    pub consumed_turns: Vec<String>,
    /// What the last finished turn decided (§16.4). Back-filled as `continue` for records
    /// written before this field existed, so an old goal reads as "nothing decided yet".
    #[serde(default = "GoalDecision::continue_decision")]
    pub last_decision: GoalDecision,
    /// How many turns the model *said* it was done in. Recorded because a person is owed the
    /// difference between "the model stopped talking" and "the work is proven"; it never
    /// advances [`GoalStatus::Completed`] and it never decides a transition — the fold reads
    /// the finished turn's own `model_done`, so an earlier claim cannot colour a later turn.
    #[serde(default)]
    pub completion_proposals: u64,
    /// `required` criteria without passing evidence at the current revision.
    #[serde(default)]
    pub uncovered: Vec<String>,
    /// Scheduler windows this goal has already accepted (D7 触发面).
    ///
    /// The store's acceptance dedupe is the hard gate — this is the readable copy of it, so a
    /// replay can be answered "already delivered" even after the goal stopped and its status no
    /// longer lets a turn start. Both together are what make one window worth one turn.
    #[serde(default)]
    pub delivered_windows: Vec<String>,
    /// Consecutive finished turns whose state was a repeat of one still in the window.
    ///
    /// The progress rule reads this: a goal that keeps buying turns while nothing about it
    /// changes (the workspace, the judged evidence, the acceptance revision) is spending
    /// without moving, and stops at the configured stagnation policy (default
    /// [`DEFAULT_STAGNATION_TURNS`]). It resets to zero on any state that
    /// was not in the window, and a person's `resume` clears it.
    #[serde(default)]
    pub idle_turns: u64,
    /// The last `stagnation_repeats` state fingerprints, oldest first.
    ///
    /// A window rather than one previous value because the escape it exists for is a cycle:
    /// an answer that alternates A/B never repeats *consecutively*, so a one-step comparison
    /// would read every turn as new work.
    #[serde(default)]
    pub progress_window: Vec<String>,
    /// The independent evaluator's answer about the turn this record last judged.
    ///
    /// A goal whose acceptance names `judge: evaluator` completes only when this fact — for
    /// this revision, this workspace digest, and a passing verdict — is on the record. The
    /// alternative was to infer "was reviewed" from the shape of the evidence, which an
    /// artifact-only acceptance does not carry: its machine proof is the artifact check, and
    /// the verdict would leave no trace at all.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_review: Option<ReviewFact>,
    /// True once this goal revision entered an effective whole-goal coverage review. A Local
    /// goal keeps that obligation across later turns — even when `last_review` is retired by a
    /// turn that did not submit for review — until a formal goal revision resets it.
    #[serde(default)]
    pub coverage_obligation: bool,
}

/// One file the evaluator read, by the path it was read at and the full-content digest.
///
/// Kept on the goal record so a completion that rests on this verdict can re-read exactly the
/// same bytes later — at attestation time and on resume — and refuse when they moved. A record
/// written before this list existed cannot prove that, and is reviewed again.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReviewMaterial {
    pub path: String,
    pub digest: String,
}

/// One independent evaluation, as the goal record keeps it.
///
/// `workspace_digest` is the tree the verdict was landed under (the digest the caller measured
/// before asking); `subject_digest` is the evaluator's own snapshot — the bytes it read. They
/// are different facts and are spelled apart.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReviewFact {
    pub parent_turn_id: String,
    pub goal_revision: u64,
    pub workspace_digest: String,
    /// The evaluator's snapshot identity. Absent on records written before it existed.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub subject_digest: String,
    /// True when this review judged required machine-checkable material for the whole goal.
    /// Local goals with an effective review use the pass gate; manual-only and check-only
    /// reviews keep their existing completion contract.
    #[serde(default)]
    pub coverage_judged: bool,
    /// The files the verdict read. `None` on an old record — it cannot prove the material it
    /// vouched for, so `evaluator_accepted` refuses it and the goal is reviewed again. `Some`
    /// with an empty list means the review had no file material (a rubric-only acceptance).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub materials: Option<Vec<ReviewMaterial>>,
    pub verdict: super::evaluator::EvaluatorVerdict,
    pub evidence_ref: String,
}

/// The default number of consecutive repetitions of an already-seen state a goal may spend
/// before it stops.
///
/// A default policy value, not a hard-coded ceiling: a goal can persist its own
/// `stagnationRepeats` in [`GoalBudget`], and the fold and the automatic continuation path
/// read that same configured value. It is deliberately not a total turn cap — a goal that
/// makes progress every turn keeps running until an explicit `maxTurns` ceiling or a settled
/// verdict stops it.
pub const DEFAULT_STAGNATION_TURNS: u64 = 6;

impl GoalDecision {
    fn continue_decision() -> GoalDecision {
        GoalDecision::Continue
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnObservation {
    pub turn_id: String,
    pub attempt: u64,
    pub workspace_digest: String,
    /// The workspace's stable content digest (no modification times), used for non-reviewed
    /// progress keys. Defaults empty for snapshots written before this field existed.
    #[serde(default)]
    pub content_digest: String,
    pub action_digest: String,
    pub artifact_digest: String,
    pub new_facts_digest: String,
    /// Model requests this turn spent.
    ///
    /// The goal runner reports `0`: `GoalProvider` already charged each request to the
    /// record's `budget_spent`, and the fold adds this field on top. A producer that reports
    /// its own usage is what this field exists for — both must never count the same request.
    pub work_requests: u64,
    pub active_ms: u64,
    pub waiting_user: bool,
    pub blocked: bool,
    pub model_done: bool,
    pub evidence: Vec<Evidence>,
}

impl GoalRecord {
    pub fn create(
        goal_id: &str,
        objective: &str,
        workspace_id: &str,
        config_ref: &str,
        acceptance: AcceptanceSpec,
        budget: GoalBudget,
        explicitly_authorized: bool,
    ) -> Result<Self, String> {
        if !explicitly_authorized {
            return Err("continuous work requires the user's explicit action".into());
        }
        if [goal_id, objective, workspace_id, config_ref]
            .iter()
            .any(|value| value.trim().is_empty())
        {
            return Err("goal identity, objective and scope are required".into());
        }
        budget.validate()?;
        acceptance.validate()?;
        acceptance.require_effective()?;
        Ok(Self {
            created_by: Some(GoalCreator::User),
            basis: None,
            basis_event_id: None,
            objective_label: None,
            model_update_note: None,
            continuation_attempts: vec![],
            goal_id: goal_id.into(),
            objective: objective.into(),
            acceptance,
            workspace_id: workspace_id.into(),
            config_ref: config_ref.into(),
            status: GoalStatus::Active,
            budget_spent: SpentBudget::default(),
            next_action: "continue".into(),
            last_turn_id: None,
            revision: 1,
            budget,
            evidence: vec![],
            last_action_digest: None,
            last_artifact_digest: None,
            last_facts_digest: None,
            replan_pending: false,
            consumed_turns: vec![],
            last_decision: GoalDecision::Continue,
            completion_proposals: 0,
            uncovered: vec![],
            delivered_windows: vec![],
            idle_turns: 0,
            progress_window: vec![],
            last_review: None,
            coverage_obligation: false,
        })
    }

    /// True only when a limit a person actually stated has been reached. No stated limit
    /// means no exhaustion: a goal is not cut off by a number nobody chose.
    ///
    /// The continuation counter is a count of goal work turns, so it is compared with no
    /// "initial turn is free" exemption: a zero cap is exhausted before the first turn.
    pub fn exhausted(&self) -> bool {
        self.budget
            .max_continuations
            .is_some_and(|max| self.budget_spent.continuations >= max)
            || self
                .budget
                .max_work_requests
                .is_some_and(|max| self.budget_spent.work_requests >= max)
            || self
                .budget
                .max_active_ms
                .is_some_and(|max| self.budget_spent.active_ms >= max)
            || self
                .budget
                .max_turns
                .is_some_and(|max| self.consumed_turns.len() as u64 >= max)
    }

    /// How many consecutive repeated states pause this goal: the configured policy, or
    /// [`DEFAULT_STAGNATION_TURNS`] when the goal states none.
    pub fn stagnation_repeats(&self) -> u64 {
        self.budget
            .stagnation_repeats
            .unwrap_or(DEFAULT_STAGNATION_TURNS)
    }

    /// Raises the stated ceilings and keeps every fact the goal already recorded.
    ///
    /// `absolute` fields replace a ceiling; `add_*` fields grow one from whatever is
    /// larger — the current ceiling or what has already been spent — so "give it ten more
    /// continuations" cannot accidentally set a ceiling below the work already done. A
    /// `null` absolute value removes that ceiling.
    ///
    /// A goal with **no** ceiling stays without one: "ten more" on an unbounded budget is
    /// still unbounded, and inventing `spent + 10` would be a ceiling nobody stated. The
    /// card's sentinel for "no ceiling" (`u64::MAX`) is read as the same fact, so a client
    /// that sends the card's budget back does not turn it into a limit.
    pub fn raise_budget(
        &mut self,
        absolute: &serde_json::Map<String, serde_json::Value>,
        additions: &serde_json::Map<String, serde_json::Value>,
    ) -> Result<(), String> {
        fn unbounded(limit: u64) -> Option<u64> {
            (limit != u64::MAX).then_some(limit)
        }
        fn read(
            map: &serde_json::Map<String, serde_json::Value>,
            name: &str,
            allow_null: bool,
        ) -> Result<Option<Option<u64>>, String> {
            match map.get(name) {
                None => Ok(None),
                Some(serde_json::Value::Null) if allow_null => Ok(Some(None)),
                Some(value) => value
                    .as_u64()
                    .map(|number| Some(Some(number)))
                    .ok_or_else(|| {
                        format!(
                            "budget field {name} must be a non-negative integer{}",
                            if allow_null { " or null" } else { "" }
                        )
                    }),
            }
        }
        fn apply(
            current: &mut Option<u64>,
            spent: u64,
            absolute: &serde_json::Map<String, serde_json::Value>,
            additions: &serde_json::Map<String, serde_json::Value>,
            absolute_name: &str,
            addition_name: &str,
        ) -> Result<(), String> {
            if let Some(replacement) = read(absolute, absolute_name, true)? {
                *current = replacement.and_then(unbounded);
            }
            if let Some(addition) = read(additions, addition_name, false)? {
                let addition = addition.expect("null additions are refused above");
                *current =
                    current.and_then(|limit| unbounded(limit.max(spent).saturating_add(addition)));
            }
            Ok(())
        }
        apply(
            &mut self.budget.max_continuations,
            self.budget_spent.continuations,
            absolute,
            additions,
            "maxContinuations",
            "addContinuations",
        )?;
        apply(
            &mut self.budget.max_work_requests,
            self.budget_spent.work_requests,
            absolute,
            additions,
            "maxWorkRequests",
            "addWorkRequests",
        )?;
        apply(
            &mut self.budget.max_active_ms,
            self.budget_spent.active_ms,
            absolute,
            additions,
            "maxActiveMs",
            "addActiveMs",
        )?;
        apply(
            &mut self.budget.max_turns,
            self.consumed_turns.len() as u64,
            absolute,
            additions,
            "maxTurns",
            "addTurns",
        )?;
        if let Some(replacement) = read(absolute, "stagnationRepeats", true)? {
            self.budget.stagnation_repeats = replacement.and_then(unbounded);
        }
        self.budget.validate()
    }

    /// A person's explicit resume: settle the reservations left by an interrupted attempt,
    /// and start the stagnation window over. This is the **only** path that clears the
    /// window; an automatic continuation is not a person deciding to start again.
    ///
    /// The attempt is counted as settled because its budget was already spent, but it is
    /// deliberately **not** written to `last_turn_id`: `resume` cannot prove that the
    /// interrupted turn reached a terminal, and a later continuation would otherwise demand
    /// a terminal for a turn that never finished.
    pub fn resume(&mut self) -> Result<(), String> {
        if matches!(self.status, GoalStatus::Completed | GoalStatus::Cancelled) {
            return Err("a terminal goal cannot resume".into());
        }
        for attempt in &self.continuation_attempts {
            if !self.consumed_turns.contains(&attempt.turn_id) {
                self.consumed_turns.push(attempt.turn_id.clone());
            }
        }
        self.idle_turns = 0;
        self.progress_window.clear();
        self.status = if self.exhausted() {
            GoalStatus::Paused
        } else {
            GoalStatus::Active
        };
        self.next_action = if self.exhausted() {
            "budget exceeded; resume with a larger budget to keep this goal's evidence"
        } else {
            "continue"
        }
        .into();
        Ok(())
    }

    /// A model's `goal.update(active)`: put a model-paused goal back to work without
    /// pretending that a person started over. The stagnation window and the budget
    /// reservations are left exactly as they were.
    pub fn activate(&mut self) -> Result<(), String> {
        if matches!(self.status, GoalStatus::Completed | GoalStatus::Cancelled) {
            return Err("a terminal goal cannot resume".into());
        }
        self.status = if self.exhausted() {
            GoalStatus::Paused
        } else {
            GoalStatus::Active
        };
        self.next_action = if self.exhausted() {
            "budget exceeded; resume with a larger budget to keep this goal's evidence"
        } else {
            "continue"
        }
        .into();
        Ok(())
    }

    /// True when a continuation was reserved but has not been settled by a finished turn
    /// (or by a person's `resume`). A continuation admission must refuse rather than buy a
    /// second turn over an unresolved reservation.
    pub fn has_unsettled_attempts(&self) -> bool {
        self.continuation_attempts
            .iter()
            .any(|attempt| !self.consumed_turns.contains(&attempt.turn_id))
    }

    /// Settle one reserved continuation that no judgement settled.
    ///
    /// Two sides reach this fact and must land it the same way: the restart pass
    /// (`recovery::reconcile_after_restart`) finds it in a store another process wrote, and
    /// `run_goal` meets it live — a review that failed after its turn finished, or a fold that
    /// refused the turn. The meaning is recovery's, not the caller's:
    ///
    /// * the continuation was admitted, so its budget is spent; the attempt is settled by
    ///   recording its turn in `consumed_turns`;
    /// * a terminal is a usable previous business turn, so it may become `lastTurnId`; a turn
    ///   without one must not (a later continuation would demand a terminal that never came);
    /// * an active goal is blocked with `reason`, because nobody judged this turn — no verdict
    ///   and no evidence are invented, and an already-stopped goal keeps its own decision.
    ///
    /// Returns whether the record changed, so a caller saves only when there is something to
    /// save and a second call is a no-op.
    pub(super) fn settle_unsettled_attempt(
        &mut self,
        turn_id: &str,
        turn_has_terminal: bool,
        reason: &str,
    ) -> bool {
        let mut changed = false;
        if !self.consumed_turns.iter().any(|seen| seen == turn_id) {
            self.consumed_turns.push(turn_id.to_string());
            changed = true;
        }
        if turn_has_terminal && self.last_turn_id.is_none() {
            self.last_turn_id = Some(turn_id.to_string());
            changed = true;
        }
        if self.status == GoalStatus::Active {
            self.status = GoalStatus::Blocked;
            self.last_decision = GoalDecision::Blocked;
            self.next_action = reason.to_string();
            changed = true;
        }
        changed
    }

    /// True when the only criteria still without passing evidence are the ones a person
    /// must attest. Machine work is finished, so a completion proposal is the right moment
    /// to ask — and the wrong moment to ask again on every turn before it.
    pub fn only_manual_work_remains(&self) -> bool {
        if self.uncovered.is_empty() {
            return false;
        }
        self.acceptance
            .criteria
            .iter()
            .filter(|criterion| criterion.required)
            .all(|criterion| {
                criterion.kind == super::CriterionKind::Manual
                    || !self.uncovered.contains(&criterion.id)
            })
    }

    /// The sentence a completed goal shows: who supplied the proof.
    ///
    /// "Covered" and "machine-verified" are different claims. A goal whose required manual
    /// criteria were attested by a person completes, and the sentence has to say so instead of
    /// letting a reader assume every criterion was independently verified.
    pub fn covered_sentence(&self) -> String {
        let attested = self
            .acceptance
            .user_attested_ids(&self.evidence, self.revision);
        if attested.is_empty() {
            "acceptance covered; inspect criterion evidence".to_string()
        } else {
            format!(
                "acceptance covered; user_attested: {} (a person's attestation, not \
                 machine-verified); inspect criterion evidence",
                attested.join(", ")
            )
        }
    }

    /// One state fingerprint for this finished turn.
    ///
    /// Deliberately **not** the answer text and **not** `evidence_ref`: both change every turn
    /// even when nothing was learned (a re-rendered sentence, a fresh verification id), so
    /// including them would make every turn look like progress and defeat the rule. What is in
    /// it: the acceptance revision, the workspace digest the turn was judged against, the
    /// uncovered set, and — per criterion — whether it passed and with whose independence.
    fn progress_fingerprint(&self, progress_key: &str) -> String {
        let mut rows: Vec<String> = self
            .evidence
            .iter()
            .map(|item| {
                format!(
                    "{}:{}:{}",
                    item.criterion_id,
                    item.passed as u8,
                    item.independence == Independence::UserAttested
                )
            })
            .collect();
        rows.sort();
        pet_kernel::canonical::sha256_digest(
            format!(
                "revision={};{};uncovered={};evidence={}",
                self.revision,
                progress_key,
                self.uncovered.join(","),
                rows.join(",")
            )
            .as_bytes(),
        )
    }

    /// Records this turn's state and answers "was it a repeat already in the window?".
    ///
    /// A repeat increments [`GoalRecord::idle_turns`]; anything not in the window is progress
    /// and resets it. The window is what catches a cycle: an alternating answer repeats the
    /// state from two turns ago, never the one from the turn before.
    fn record_progress(&mut self, progress_key: &str) -> bool {
        let fingerprint = self.progress_fingerprint(progress_key);
        let repeated = self.progress_window.contains(&fingerprint);
        self.idle_turns = if repeated {
            self.idle_turns.saturating_add(1)
        } else {
            0
        };
        self.progress_window.push(fingerprint);
        let window = self.stagnation_repeats() as usize;
        while self.progress_window.len() > window {
            self.progress_window.remove(0);
        }
        repeated
    }

    /// The state a goal is in when no further turn could change its verdict.
    ///
    /// Three ways for that to happen, every one of them "another turn would prove nothing":
    ///
    /// * the acceptance has no required criterion, so no verdict could ever be complete;
    /// * every required criterion has passing evidence, but a **deterministic** finding that
    ///   no required criterion names is red — completion is blocked on something working
    ///   harder cannot fix;
    /// * every required criterion is settled and what is left are `manual` ones a person
    ///   already attested. That is not machine-verified, so it is deliberately **not**
    ///   [`GoalStatus::Completed`]; the goal simply stops buying turns.
    ///
    /// `uncovered` is passed in because a caller may have just recomputed it from a
    /// different evidence set than this record holds (the resume gate, before any turn).
    pub fn settled_verdict(
        &self,
        uncovered: &[String],
    ) -> Option<(GoalStatus, GoalDecision, String)> {
        if !uncovered.is_empty() {
            return None;
        }
        if !self.acceptance.has_required() {
            return Some((
                GoalStatus::Paused,
                GoalDecision::Pause,
                "no required criterion: this goal has no way to be complete; add a required \
                 criterion to its acceptance, then resume"
                    .into(),
            ));
        }
        let blocking =
            self.acceptance
                .deterministic_red_ids(&self.evidence, self.revision, None, None);
        if !blocking.is_empty() {
            return Some((
                GoalStatus::Paused,
                GoalDecision::Pause,
                format!(
                    "every required criterion is met, but the deterministic criterion {} is \
                     red: completion stays blocked until it passes or leaves the acceptance",
                    blocking.join(", ")
                ),
            ));
        }
        Some((
            GoalStatus::WaitingUser,
            GoalDecision::AskUser,
            "every required criterion is settled: machine evidence passes and manual criteria \
             are user_attested; no further turn runs until the acceptance changes"
                .into(),
        ))
    }

    /// True when the evidence on this record already proves every `required` criterion for this
    /// revision and this workspace state — the resume check, asked *before* a turn is bought.
    ///
    /// For a goal the host handed to an independent evaluator, coverage alone is not the
    /// answer: the completion also needs that evaluator's pass at this revision and tree, or a
    /// crash between writing evidence and writing the status would finish the goal with the
    /// producing turn as its only judge.
    pub fn covered_on_resume(&self, workspace: &std::path::Path, digest: &str) -> bool {
        self.review_coverage_accepted(workspace, digest)
            && self
                .acceptance
                .covered_on_resume(&self.evidence, self.revision, digest)
    }

    /// Whether an acceptance judged by the independent evaluator has that evaluator's pass for
    /// this revision and this tree.
    ///
    /// `true` for goals judged locally, and for evaluator goals whose required remainder is a
    /// person's attestations: there is nothing machine-checkable to send, and demanding a
    /// verdict about nothing would deadlock the goal.
    pub fn evaluator_accepted(&self, workspace: &std::path::Path, digest: &str) -> bool {
        if !self.evaluator_judged() {
            return true;
        }
        self.last_review
            .as_ref()
            .is_some_and(|review| self.review_fact_accepted(review, workspace, digest))
    }

    /// True when an effective whole-goal review must accept this revision and tree before the
    /// goal can complete. A Local goal whose review actually judged required machine-checkable
    /// material is covered by that verdict; an unreviewed or manual/check-only Local goal keeps
    /// its existing contract.
    pub fn review_coverage_required(&self) -> bool {
        self.evaluator_judged()
            || self.coverage_obligation
            || self
                .last_review
                .as_ref()
                .is_some_and(|review| review.coverage_judged)
    }

    /// Whether the effective whole-goal review accepted this revision and tree. `true` when no
    /// such review exists, so manual-only and unreviewed Local goals do not gain a new gate.
    pub fn review_coverage_accepted(&self, workspace: &std::path::Path, digest: &str) -> bool {
        if self.evaluator_judged() {
            return self.evaluator_accepted(workspace, digest);
        }
        if self.coverage_obligation
            || self
                .last_review
                .as_ref()
                .is_some_and(|review| review.coverage_judged)
        {
            return self.last_review.as_ref().is_some_and(|review| {
                review.coverage_judged && self.review_fact_accepted(review, workspace, digest)
            });
        }
        true
    }

    /// One review's acceptance of the revision and tree it actually read.
    fn review_fact_accepted(
        &self,
        review: &ReviewFact,
        workspace: &std::path::Path,
        digest: &str,
    ) -> bool {
        if review.goal_revision != self.revision
            || review.workspace_digest != digest
            // The verdict must be about the turn whose evidence this record carries.
            || self.last_turn_id.as_deref() != Some(review.parent_turn_id.as_str())
            || review.verdict != super::evaluator::EvaluatorVerdict::Pass
            || review.evidence_ref.trim().is_empty()
        {
            return false;
        }
        // The verdict is a claim about the files it read. Attestation and resume are later
        // than that reading, so they re-read the same paths with the same digest rule the
        // evaluator used — a deliverable that moved since (even inside a directory the
        // workspace walk ignores) is not what was accepted. A record that predates the list
        // cannot prove it either, and is reviewed again.
        let Some(materials) = &review.materials else {
            return false;
        };
        let pairs: Vec<(String, String)> = materials
            .iter()
            .map(|material| (material.path.clone(), material.digest.clone()))
            .collect();
        super::evaluator::changed_materials(workspace, &pairs).is_empty()
    }

    /// True when completing this record needs an independent evaluator's verdict.
    pub fn evaluator_judged(&self) -> bool {
        self.acceptance.judge == super::GoalJudge::Evaluator
            && self.acceptance.has_required_reviewable()
    }

    /// One finished turn: judge, then decide (§16.4). The order is the requirement.
    ///
    /// 1. Within the hard budget, acceptance is judged first. Evidence is the only thing that
    ///    can complete a goal; exceeding a hard limit cannot be reported as success.
    /// 2. Then the stop reasons, most specific first: unknown execution, a person's absence, an
    ///    exhausted budget, and only then whether another turn could produce anything new.
    pub fn finish_turn(&mut self, turn: TurnObservation) -> Result<(), String> {
        self.fold_observation(turn, true, None)
    }

    /// One finished turn plus the review the turn asked for, when it asked for one.
    ///
    /// `review` is the evaluator's answer about this turn's subject (including its `unknown`
    /// answers). It decides two things here: whether an evaluator-judged goal may complete, and
    /// which verdict the record keeps as its `lastReview`.
    pub(super) fn fold_observation(
        &mut self,
        turn: TurnObservation,
        count_turn: bool,
        review: Option<&super::review::ReviewRequest>,
    ) -> Result<(), String> {
        let requested_review = review.is_some();
        if self.consumed_turns.contains(&turn.turn_id) {
            return Ok(());
        }
        if self.status != GoalStatus::Active {
            return Err("goal is not active".into());
        }
        // A goal work turn is counted exactly once, whoever started it. The two sides split
        // the job: `run_goal` and the page's continuation reserve the turn *before* it runs
        // (and record it in `continuation_attempts`), so this side only counts a turn that
        // arrived without a reservation — a turn judged directly against the service. The
        // attempt list is what makes both halves idempotent: a reserved turn is never counted
        // twice, and a replayed finished turn returns at the duplicate check above.
        if count_turn
            && !self
                .continuation_attempts
                .iter()
                .any(|attempt| attempt.turn_id == turn.turn_id)
        {
            self.budget_spent.continuations = self.budget_spent.continuations.saturating_add(1);
        }
        self.budget_spent.work_requests = self
            .budget_spent
            .work_requests
            .saturating_add(turn.work_requests);
        self.budget_spent.active_ms = self.budget_spent.active_ms.saturating_add(turn.active_ms);
        self.evidence = turn.evidence;
        if turn.model_done {
            self.completion_proposals = self.completion_proposals.saturating_add(1);
        }
        self.uncovered = self.acceptance.uncovered(&self.evidence, self.revision);
        // An effective whole-goal coverage review binds this revision for good: later turns
        // may retire the last verdict, but only a formal goal revision clears the obligation.
        if review.is_some_and(|request| request.coverage_judged) {
            self.coverage_obligation = true;
        }
        // Whether the review that this turn asked for accepted *this* revision and *this* tree.
        // A pass about another digest is a pass about another deliverable. While a coverage
        // obligation is live, only a review that actually judged that coverage can satisfy it.
        let evaluator_required = self.evaluator_judged();
        let coverage_required = evaluator_required || self.coverage_obligation;
        let review_passed = review.is_some_and(|request| {
            request.verdict.is_pass()
                && request.workspace_digest == turn.workspace_digest
                && (!coverage_required || evaluator_required || request.coverage_judged)
        });
        let acceptance_covered = self.acceptance.covered(
            &self.evidence,
            self.revision,
            &turn.workspace_digest,
            turn.attempt,
        );
        // An evaluator-judged goal needs its evaluator, not only its evidence: the acceptance's
        // machine criteria can all be green (an artifact check, a command) while the verdict
        // that was asked for never came back. A Local goal that entered effective coverage
        // review keeps the same gate for the rest of this revision.
        let covered = acceptance_covered && (!coverage_required || review_passed);
        // The verdict is about **this** turn's evidence, so it is replaced with the evidence:
        // a turn that was not reviewed retires the previous turn's pass instead of leaving it
        // beside new proof. Otherwise A's DONE could complete B's work (A passed, B's check
        // went green) — exactly the cross-turn borrow the parent-turn check refuses.
        self.last_review = review.map(|request| ReviewFact {
            parent_turn_id: turn.turn_id.clone(),
            goal_revision: self.revision,
            workspace_digest: request.workspace_digest.clone(),
            subject_digest: request.subject_digest.clone(),
            coverage_judged: request.coverage_judged,
            materials: Some(
                request
                    .reviewed_materials
                    .iter()
                    .map(|material| ReviewMaterial {
                        path: material.path.clone(),
                        digest: material.digest.clone(),
                    })
                    .collect(),
            ),
            verdict: request.verdict,
            evidence_ref: request.evaluator_evidence_ref.clone(),
        });
        // The progress ledger is updated for every finished turn, before the stop reasons are
        // weighed: a turn that changed nothing is what the stagnation rule counts, and a turn
        // that changed anything it could have changed *the answer* with is what resets it.
        //
        // The verdict, in the words the pause sentences below use.
        let review_reason = match review {
            Some(request) => format!(
                " ({}{})",
                request.verdict.as_str(),
                request
                    .reason
                    .as_deref()
                    .map(|reason| format!(": {reason}"))
                    .unwrap_or_default()
            ),
            None => String::new(),
        };
        let stagnation = self.stagnation_repeats();
        let stagnation_source = if self.budget.stagnation_repeats.is_some() {
            "configured"
        } else {
            "default"
        };
        let progress_key = match review {
            // The review computed the stable projection of the question it asked: the material
            // answering the criteria this turn did not prove — which is the whole deliverable
            // once nothing is owed — plus the pinned rubrics and the verdict. While something
            // is owed, a file that already has its proof cannot change the answer, so a
            // producer rewriting it every turn is churn, not progress; a required file that
            // stays missing keeps its criterion in `uncovered`, so that churn cannot mask the
            // stall either. A reviewed turn never keys on the workspace digest (it holds
            // modification times), nor on the snapshot digest (it names this turn's evidence
            // references, which change every turn).
            Some(request) => format!(
                "review={};verdict={}",
                request.progress_key(&self.uncovered),
                request.verdict.as_str()
            ),
            // A non-reviewed turn keys on the tree's stable **content** digest — paths,
            // sizes and content hashes, with no modification times — plus the evidence rows
            // in the fingerprint. Touching or rewriting a file with the same bytes is not
            // progress; changing what the workspace contains is.
            None => format!("content={}", turn.content_digest),
        };
        self.record_progress(&progress_key);
        let turns_after_fold = self.consumed_turns.len() as u64 + 1;
        let max_turns_reached = self
            .budget
            .max_turns
            .is_some_and(|max| turns_after_fold >= max);
        let over_budget = self
            .budget
            .max_work_requests
            .is_some_and(|max| self.budget_spent.work_requests > max)
            || self
                .budget
                .max_active_ms
                .is_some_and(|max| self.budget_spent.active_ms > max)
            || self
                .budget
                .max_continuations
                .is_some_and(|max| self.budget_spent.continuations > max);
        let (status, decision, next_action) = if over_budget {
            (
                GoalStatus::Paused,
                GoalDecision::Pause,
                "budget exceeded; inspect recorded usage before resuming".to_string(),
            )
        } else if covered {
            (
                GoalStatus::Completed,
                GoalDecision::Complete,
                self.covered_sentence(),
            )
        } else if turn.blocked {
            (
                GoalStatus::Blocked,
                GoalDecision::Blocked,
                "resolve the reported blocker".to_string(),
            )
        } else if turn.waiting_user {
            (
                GoalStatus::WaitingUser,
                GoalDecision::AskUser,
                "wait for the user's answer; nobody was attached to answer this turn".to_string(),
            )
        } else if requested_review
            && self.only_manual_work_remains()
            && self
                .acceptance
                .deterministic_red_ids(&self.evidence, self.revision, None, None)
                .is_empty()
        {
            (
                GoalStatus::WaitingReview,
                GoalDecision::AskUser,
                "manual acceptance requires an explicit user attestation; work submitted for review".to_string(),
            )
        } else if self.exhausted() || max_turns_reached {
            let next_action = if max_turns_reached && !self.exhausted() {
                let max = self.budget.max_turns.unwrap_or(turns_after_fold);
                format!(
                    "turn budget exceeded: {turns_after_fold} of at most {max} goal turns \
                     (maxTurns configured); raise the budget, then resume"
                )
            } else {
                "budget exceeded; inspect recorded usage before resuming".to_string()
            };
            (GoalStatus::Paused, GoalDecision::Pause, next_action)
        } else if coverage_required
            && !review_passed
            && review.is_some_and(|request| request.reviewer_unavailable)
        {
            // A reviewer that cannot run at all will refuse every turn it is asked: the goal
            // can never get the verdict its acceptance names, so the first turn that learns
            // that is the last one it buys. This deliberately does **not** wait for
            // `acceptance_covered`: a required rubric is only ever covered by that verdict, so
            // gating the pause on coverage made a mixed acceptance loop forever while the
            // producer churned the artifact.
            (
                GoalStatus::Paused,
                GoalDecision::Pause,
                format!(
                    "the independent evaluator cannot run for this goal{review_reason}; configure the reviewer role (or remove judge=evaluator), then resume"
                ),
            )
        } else if coverage_required && acceptance_covered && !review_passed {
            // Every machine criterion covers this turn — and the goal still does not complete,
            // because the evaluator its acceptance names has not accepted it.
            //
            // Another turn is only worth buying when it could change the answer: a verdict
            // that keeps coming back `continue`/`unknown` over an unchanged deliverable is the
            // stagnation rule's case. It stops here instead of looping inside this branch,
            // which used to sit above the stagnation check and return `Continue` forever.
            if self.idle_turns >= stagnation {
                (
                    GoalStatus::Paused,
                    GoalDecision::Pause,
                    format!(
                        "no progress: the same state/evidence digest repeated {stagnation} \
                         consecutive turns (stagnation_repeats={stagnation}, \
                         {stagnation_source}): the independent evaluator has not accepted the \
                         same deliverable{review_reason}; change the approach, then resume"
                    ),
                )
            } else {
                (
                    GoalStatus::Active,
                    GoalDecision::Continue,
                    format!(
                        "the independent evaluator did not accept this turn{review_reason}; the goal cannot complete without its verdict"
                    ),
                )
            }
        } else if let Some(settled) = self.settled_verdict(&self.uncovered) {
            // No turn could change this verdict: no required criterion is missing, and
            // completion is either blocked by a deterministic red finding or settled on a
            // person's attestation. This comes before the progress rules because there is
            // nothing left for a replanning turn to find.
            settled
        } else if self.idle_turns >= stagnation {
            // The turns keep coming and the state keeps repeating: the workspace content,
            // the judged evidence, the acceptance revision and the uncovered set are all
            // unchanged. A person can resume (the window is cleared by `resume`), but another
            // turn on its own would only repeat the same sentence.
            (
                GoalStatus::Paused,
                GoalDecision::Pause,
                format!(
                    "no progress: the same state/evidence digest repeated {stagnation} \
                     consecutive turns (stagnation_repeats={stagnation}, {stagnation_source}): \
                     the workspace content, the judged evidence and the acceptance revision \
                     are unchanged; change the approach, then resume"
                ),
            )
        } else {
            let repeated = self.last_action_digest.as_ref() == Some(&turn.action_digest)
                && self.last_artifact_digest.as_ref() == Some(&turn.artifact_digest);
            let no_facts = self.last_facts_digest.as_ref() == Some(&turn.new_facts_digest);
            if self.replan_pending && no_facts {
                (
                    GoalStatus::Paused,
                    GoalDecision::Pause,
                    "provide new facts or choose a different action before resuming".to_string(),
                )
            } else if repeated {
                (
                    GoalStatus::Active,
                    GoalDecision::Replan,
                    "replan".to_string(),
                )
            } else if turn.model_done && self.only_manual_work_remains() {
                // A manual criterion is a person's decision, not a per-turn checkpoint. The
                // model's completion proposal is exactly the moment that decision is owed;
                // waiting before that is what made every open goal stop after one turn.
                (
                    GoalStatus::WaitingUser,
                    GoalDecision::AskUser,
                    "manual acceptance requires an explicit user attestation; the model proposed completion"
                        .to_string(),
                )
            } else {
                // The uncovered list is *this* turn's. A completion claimed earlier must not
                // put its sentence on a turn that did not claim it, and a turn that names no
                // criterion is a turn the model cannot act on.
                (
                    GoalStatus::Active,
                    GoalDecision::Continue,
                    format!(
                        "continue: {} has no passing evidence",
                        self.uncovered.join(", ")
                    ),
                )
            }
        };
        self.status = status;
        self.last_decision = decision;
        self.next_action = next_action;
        // The replanning flag follows the decision, so the two can never disagree: one
        // replanning turn is what `Replan` grants, and only new facts clear it.
        match decision {
            GoalDecision::Replan => self.replan_pending = true,
            GoalDecision::Continue => self.replan_pending = false,
            _ => {}
        }
        self.last_action_digest = Some(turn.action_digest);
        self.last_artifact_digest = Some(turn.artifact_digest);
        self.last_facts_digest = Some(turn.new_facts_digest);
        self.last_turn_id = Some(turn.turn_id.clone());
        if count_turn {
            self.consumed_turns.push(turn.turn_id);
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn goal() -> GoalRecord {
        let acceptance: AcceptanceSpec = serde_json::from_value(serde_json::json!({
            "mode": "all",
            "criteria": [{
                "id": "check:ready",
                "statement": "the workspace is ready",
                "required": true,
                "kind": "check",
                "evidence": {
                    "command": ["checker"],
                    "cwd": ".",
                    "timeoutMs": 1000,
                    "maxOutputBytes": 4096,
                    "expectedExit": 0
                },
                "independence": "machine"
            }]
        }))
        .expect("acceptance");
        GoalRecord::create(
            "goal:stall",
            "keep going",
            "ws:1",
            "config:1",
            acceptance,
            GoalBudget::default(),
            true,
        )
        .expect("goal")
    }

    fn turn(id: &str, workspace: &str) -> TurnObservation {
        TurnObservation {
            turn_id: id.into(),
            attempt: 1,
            workspace_digest: workspace.into(),
            content_digest: workspace.into(),
            action_digest: "sha256:same-action".into(),
            artifact_digest: workspace.into(),
            new_facts_digest: format!("facts:{workspace}"),
            work_requests: 0,
            active_ms: 1,
            waiting_user: false,
            blocked: false,
            model_done: false,
            evidence: vec![],
        }
    }

    /// The escape the one-step comparison misses: A, B, A, B … never repeats consecutively.
    #[test]
    fn a_user_resume_clears_the_window_but_a_model_activation_does_not() {
        let mut goal = goal();
        goal.idle_turns = 3;
        goal.progress_window = vec!["fingerprint".into()];
        goal.status = GoalStatus::Paused;
        goal.activate().expect("model activation");
        assert_eq!(goal.status, GoalStatus::Active);
        assert_eq!(goal.idle_turns, 3, "a model resume is not progress");
        assert_eq!(goal.progress_window, vec!["fingerprint"]);
        goal.status = GoalStatus::Paused;
        goal.continuation_attempts = vec![ContinuationAttempt {
            turn_id: "turn:interrupted".into(),
            backoff_ms: 0,
            not_before_ms: 0,
            started_at_ms: 1,
        }];
        goal.resume().expect("user resume");
        assert_eq!(goal.idle_turns, 0);
        assert!(goal.progress_window.is_empty());
        assert_eq!(goal.consumed_turns, vec!["turn:interrupted"]);
        assert_eq!(
            goal.last_turn_id, None,
            "a resume cannot claim an interrupted attempt was the last business turn"
        );
    }

    #[test]
    fn a_two_state_cycle_pauses_at_the_stagnation_bound() {
        let mut goal = goal();
        let stagnation = goal.stagnation_repeats();
        let mut turns = 0;
        while goal.status == GoalStatus::Active {
            let workspace = if turns % 2 == 0 { "ws:a" } else { "ws:b" };
            goal.finish_turn(turn(&format!("turn:{turns}"), workspace))
                .expect("turn");
            turns += 1;
            assert!(
                turns <= stagnation as usize + 3,
                "a two-state cycle has to stop: {}",
                goal.next_action
            );
        }
        assert_eq!(goal.status, GoalStatus::Paused);
        assert_eq!(goal.last_decision, GoalDecision::Pause);
        assert!(
            goal.next_action.contains("no progress"),
            "{}",
            goal.next_action
        );
        assert!(
            goal.next_action
                .contains("same state/evidence digest repeated"),
            "the pause names the repeated digest: {}",
            goal.next_action
        );
        assert!(
            goal.next_action
                .contains(&format!("stagnation_repeats={stagnation}")),
            "the pause names the policy value: {}",
            goal.next_action
        );
        // The first sighting of each state is progress; every repeat after it is not.
        assert_eq!(turns, stagnation as usize + 2);
        assert_eq!(goal.idle_turns, stagnation);
    }

    #[test]
    fn a_changed_workspace_resets_the_stall() {
        let mut goal = goal();
        // A two-state cycle climbs the idle counter without tripping the consecutive-repeat
        // rule; after K-1 repeats a new state is progress again.
        let stagnation = goal.stagnation_repeats();
        for index in 0..stagnation + 1 {
            let workspace = if index % 2 == 0 { "ws:a" } else { "ws:b" };
            goal.finish_turn(turn(&format!("turn:{index}"), workspace))
                .expect("turn");
            assert_eq!(goal.status, GoalStatus::Active, "{}", goal.next_action);
        }
        assert_eq!(goal.idle_turns, stagnation - 1);
        goal.finish_turn(turn("turn:new", "ws:c")).expect("turn");
        assert_eq!(goal.status, GoalStatus::Active);
        assert_eq!(goal.idle_turns, 0, "a changed workspace is progress");
    }

    #[test]
    fn ten_turns_of_progress_are_not_a_stall() {
        let mut goal = goal();
        for index in 0..10 {
            goal.finish_turn(turn(&format!("turn:{index}"), &format!("ws:{index}")))
                .expect("turn");
            assert_eq!(
                goal.status,
                GoalStatus::Active,
                "turn {}: {}",
                index + 1,
                goal.next_action
            );
        }
        assert_eq!(goal.idle_turns, 0);
    }

    #[test]
    fn progress_beyond_the_default_window_is_not_a_stall() {
        let mut goal = goal();
        assert!(goal.budget.max_turns.is_none(), "no default cumulative cap");
        let turns = DEFAULT_STAGNATION_TURNS * 3;
        for index in 0..turns {
            goal.finish_turn(turn(&format!("turn:{index}"), &format!("ws:{index}")))
                .expect("turn");
            assert_eq!(
                goal.status,
                GoalStatus::Active,
                "turn {}: {}",
                index + 1,
                goal.next_action
            );
        }
        assert_eq!(goal.idle_turns, 0);
    }

    #[test]
    fn same_content_digest_stalls_while_workspace_digest_changes() {
        let mut goal = goal();
        let stagnation = goal.stagnation_repeats();
        for index in 0..=stagnation {
            let mut observation = turn(&format!("turn:{index}"), "content:same");
            // Only the content digest is the non-reviewed progress key; a changed workspace
            // digest (for example a rewritten modification time) is not progress.
            observation.workspace_digest = format!("workspace:mtime-{index}");
            observation.artifact_digest = observation.workspace_digest.clone();
            goal.finish_turn(observation).expect("turn");
        }
        assert_eq!(goal.status, GoalStatus::Paused);
        assert_eq!(goal.last_decision, GoalDecision::Pause);
        assert_eq!(goal.idle_turns, stagnation);
        assert!(
            goal.next_action.contains("no progress"),
            "{}",
            goal.next_action
        );
    }

    #[test]
    fn explicit_max_turns_stops_a_goal_that_keeps_making_progress() {
        let mut goal = goal();
        goal.budget.max_turns = Some(4);
        for index in 0..3 {
            goal.finish_turn(turn(&format!("turn:{index}"), &format!("ws:{index}")))
                .expect("turn");
            assert_eq!(goal.status, GoalStatus::Active, "{}", goal.next_action);
        }
        goal.finish_turn(turn("turn:3", "ws:3")).expect("turn");
        assert_eq!(goal.status, GoalStatus::Paused);
        assert_eq!(goal.last_decision, GoalDecision::Pause);
        assert!(
            goal.next_action.contains("maxTurns") && goal.next_action.contains('4'),
            "the pause names the configured turn budget: {}",
            goal.next_action
        );
        assert!(goal.exhausted(), "the admission path sees the same ceiling");
    }

    #[test]
    fn configured_stagnation_repeats_sets_the_window_and_names_its_source() {
        let mut goal = goal();
        goal.budget.stagnation_repeats = Some(3);
        assert_eq!(goal.stagnation_repeats(), 3);
        let mut turns = 0;
        while goal.status == GoalStatus::Active {
            let workspace = if turns % 2 == 0 { "ws:a" } else { "ws:b" };
            goal.finish_turn(turn(&format!("turn:{turns}"), workspace))
                .expect("turn");
            turns += 1;
            assert!(turns <= 10, "the configured window has to stop the cycle");
        }
        assert_eq!(turns, 5, "first sighting plus three repeats of the cycle");
        assert_eq!(goal.idle_turns, 3);
        assert_eq!(goal.progress_window.len(), 3);
        assert!(
            goal.next_action
                .contains("stagnation_repeats=3, configured"),
            "the pause names the configured policy: {}",
            goal.next_action
        );
    }

    #[test]
    fn a_zero_stagnation_policy_is_refused() {
        let budget = GoalBudget {
            stagnation_repeats: Some(0),
            ..Default::default()
        };
        assert!(budget.validate().is_err());
        let mut record = goal();
        let absolute = serde_json::json!({"stagnationRepeats": 0});
        assert!(record
            .raise_budget(absolute.as_object().unwrap(), &serde_json::Map::new(),)
            .is_err());
    }

    #[test]
    fn every_finished_turn_counts_including_the_first() {
        let mut goal = goal();
        goal.budget.max_continuations = Some(2);
        goal.finish_turn(turn("turn:1", "ws:a")).expect("first");
        assert_eq!(
            goal.budget_spent.continuations, 1,
            "the first turn is goal work"
        );
        assert_eq!(goal.status, GoalStatus::Active);
        goal.finish_turn(turn("turn:2", "ws:b")).expect("second");
        assert_eq!(goal.budget_spent.continuations, 2);
        assert_eq!(
            goal.status,
            GoalStatus::Paused,
            "two continuations buy two turns"
        );
    }

    #[test]
    fn a_reserved_turn_is_not_counted_twice_and_a_replay_counts_nothing() {
        let mut goal = goal();
        // Exactly the state the runner leaves after reserving a turn: the attempt is recorded
        // and the counter already moved.
        goal.continuation_attempts.push(ContinuationAttempt {
            turn_id: "turn:1".into(),
            backoff_ms: 0,
            not_before_ms: 0,
            started_at_ms: 1,
        });
        goal.budget_spent.continuations = 1;
        goal.finish_turn(turn("turn:1", "ws:a"))
            .expect("reserved turn");
        assert_eq!(
            goal.budget_spent.continuations, 1,
            "a turn reserved before it ran is not counted again by the fold"
        );
        goal.finish_turn(turn("turn:1", "ws:a")).expect("replay");
        assert_eq!(goal.budget_spent.continuations, 1);
        assert_eq!(goal.consumed_turns.len(), 1);
    }

    #[test]
    fn a_zero_continuation_budget_is_exhausted_before_the_first_turn() {
        let mut goal = goal();
        goal.budget.max_continuations = Some(0);
        assert!(goal.exhausted(), "zero buys no goal turn");
        goal.resume().expect("resume");
        assert_eq!(goal.status, GoalStatus::Paused);
        assert!(goal.next_action.contains("budget"));
        assert_eq!(goal.budget_spent.continuations, 0);
    }

    #[test]
    fn resume_clears_the_stall_window() {
        let mut goal = goal();
        let stagnation = goal.stagnation_repeats();
        let mut turns = 0;
        while goal.status == GoalStatus::Active {
            let workspace = if turns % 2 == 0 { "ws:a" } else { "ws:b" };
            goal.finish_turn(turn(&format!("turn:{turns}"), workspace))
                .expect("turn");
            turns += 1;
            assert!(turns <= stagnation as usize + 3);
        }
        assert_eq!(goal.status, GoalStatus::Paused);
        goal.resume().expect("resume");
        assert_eq!(goal.status, GoalStatus::Active);
        assert_eq!(goal.idle_turns, 0);
        assert!(goal.progress_window.is_empty());
        // The state that stalled it is a fresh sighting after the person's resume.
        goal.finish_turn(turn("turn:after-resume", "ws:a"))
            .expect("turn");
        assert_eq!(goal.status, GoalStatus::Active, "{}", goal.next_action);
        assert_eq!(goal.idle_turns, 0);
    }

    fn evaluator_goal() -> GoalRecord {
        let acceptance: AcceptanceSpec = serde_json::from_value(serde_json::json!({
            "mode": "all",
            "judge": "evaluator",
            "criteria": [
                {
                    "id": "file",
                    "statement": "the report is on disk",
                    "required": true,
                    "kind": "artifact",
                    "evidence": {"path": "report.txt", "expect": {"exists": true}},
                    "independence": "machine"
                },
                {
                    "id": "check:ready",
                    "statement": "the condition holds",
                    "required": true,
                    "kind": "check",
                    "evidence": {
                        "command": ["checker"],
                        "cwd": ".",
                        "timeoutMs": 1000,
                        "maxOutputBytes": 4096,
                        "expectedExit": 0
                    },
                    "independence": "machine"
                }
            ]
        }))
        .expect("acceptance");
        GoalRecord::create(
            "goal:review",
            "deliver the report",
            "ws:1",
            "config:1",
            acceptance,
            GoalBudget::default(),
            true,
        )
        .expect("goal")
    }

    fn proof(criterion: &str, workspace: &str, passed: bool) -> Evidence {
        let proof_source = if criterion == "file" {
            super::super::ProofSource::verifier(
                pet_loop::verify::ARTIFACT_VERIFIER_ID,
                pet_loop::verify::ARTIFACT_VERIFIER_VERSION,
            )
        } else {
            super::super::ProofSource::verifier(
                pet_loop::verify::VERIFIER_ID,
                pet_loop::verify::VERIFIER_VERSION,
            )
        };
        Evidence {
            criterion_id: criterion.into(),
            goal_revision: 1,
            workspace_digest: workspace.into(),
            attempt: 1,
            evidence_ref: format!("blob:{criterion}"),
            independence: Independence::Machine,
            passed,
            proof_source: Some(proof_source),
        }
    }

    /// The path a reviewed fixture names. Only read when a review lists files; none of these
    /// fixtures does, so the empty material list never touches the filesystem.
    const TREE: &str = "workspace";

    fn review_pass(parent_turn: &str, workspace: &str) -> super::super::review::ReviewRequest {
        super::super::review::ReviewRequest {
            criterion_revision: 1,
            count_turn: true,
            verdict: super::super::evaluator::EvaluatorVerdict::Pass,
            coverage_judged: true,
            parent_turn_id: parent_turn.into(),
            workspace_digest: workspace.into(),
            subject_digest: workspace.into(),
            progress_materials: Vec::new(),
            progress_rubrics: Vec::new(),
            reviewed_materials: Vec::new(),
            cancel: pet_kernel::CancelToken::new(),
            registration: None,
            stopped: super::super::review::ReviewStop::Cancel,
            reviewer_unavailable: false,
            evaluator_id: "evaluator:test".into(),
            evaluator_evidence_ref: "blob:review".into(),
            reason: None,
        }
    }

    /// A turn that was not reviewed retires the previous turn's verdict.
    ///
    /// A passed, B's check went green without any review: the record must not keep A's PASS
    /// beside B's evidence, or a resume would complete B's work with A's verdict.
    #[test]
    fn a_turn_without_a_review_retires_the_previous_verdict() {
        let mut goal = evaluator_goal();
        let digest = "sha256:tree";
        let mut first = turn("turn:a", digest);
        first.evidence = vec![
            proof("file", digest, true),
            proof("check:ready", digest, false),
        ];
        goal.fold_observation(first, true, Some(&review_pass("turn:a", digest)))
            .expect("turn a");
        assert!(
            goal.evaluator_accepted(std::path::Path::new(TREE), digest),
            "A's verdict is on the record and bound to A: {}",
            goal.next_action
        );
        assert!(
            !goal.covered_on_resume(std::path::Path::new(TREE), digest),
            "A's check was red"
        );

        let mut second = turn("turn:b", digest);
        second.attempt = 2;
        second.evidence = vec![
            proof("file", digest, true),
            proof("check:ready", digest, true),
        ];
        goal.fold_observation(second, true, None).expect("turn b");
        assert!(
            goal.last_review.is_none(),
            "B was not reviewed, so A's verdict must not survive beside B's evidence"
        );
        assert!(!goal.evaluator_accepted(std::path::Path::new(TREE), digest));
        assert!(
            !goal.covered_on_resume(std::path::Path::new(TREE), digest),
            "resume must not complete B on A's pass: {}",
            goal.next_action
        );
        assert_ne!(goal.status, GoalStatus::Completed, "{}", goal.next_action);
    }

    /// A replay of a turn that already finished is not a new judgement: the verdict stays.
    ///
    /// This is why "a new turn's `unknown` retires the pass" is safe: the only path that could
    /// overwrite a pass on the same evidence is a replay, and a replay never reaches the fold's
    /// decision at all.
    #[test]
    fn a_replayed_turn_keeps_its_verdict() {
        let mut goal = evaluator_goal();
        let digest = "sha256:tree";
        let mut first = turn("turn:a", digest);
        first.evidence = vec![proof("file", digest, true)];
        goal.fold_observation(first, true, Some(&review_pass("turn:a", digest)))
            .expect("turn a");
        assert!(goal.evaluator_accepted(std::path::Path::new(TREE), digest));
        let evidence = goal.evidence.len();

        let mut replay = turn("turn:a", digest);
        replay.evidence = vec![];
        goal.fold_observation(replay, true, None)
            .expect("a replay is a no-op");
        assert!(
            goal.evaluator_accepted(std::path::Path::new(TREE), digest),
            "a replay must not retire the pass it already recorded"
        );
        assert_eq!(goal.evidence.len(), evidence);
    }

    /// A verdict that names another turn is not this turn's verdict, even if the record kept it.
    #[test]
    fn a_verdict_bound_to_another_turn_does_not_count() {
        let mut goal = evaluator_goal();
        let digest = "sha256:tree";
        let mut first = turn("turn:a", digest);
        first.evidence = vec![proof("file", digest, true)];
        goal.fold_observation(first, true, Some(&review_pass("turn:a", digest)))
            .expect("turn a");
        assert!(goal.evaluator_accepted(std::path::Path::new(TREE), digest));
        goal.last_turn_id = Some("turn:b".into());
        assert!(
            !goal.evaluator_accepted(std::path::Path::new(TREE), digest),
            "the verdict must name the turn the evidence came from"
        );
    }

    fn reserved(turn_id: &str) -> ContinuationAttempt {
        ContinuationAttempt {
            turn_id: turn_id.into(),
            backoff_ms: 0,
            not_before_ms: 0,
            started_at_ms: 1,
        }
    }

    /// A continuation that no judgement settled is settled one way: spent, blocked with the
    /// reason, and only a turn with a terminal may become the previous business turn. The
    /// live runner's error exits and the restart pass both call this, so they cannot drift.
    #[test]
    fn an_unsettled_attempt_is_settled_once_with_or_without_a_terminal() {
        let mut unfolded = goal();
        unfolded.continuation_attempts.push(reserved("turn:b"));
        assert!(unfolded.settle_unsettled_attempt("turn:b", true, "unfolded"));
        assert_eq!(unfolded.status, GoalStatus::Blocked);
        assert_eq!(unfolded.last_decision, GoalDecision::Blocked);
        assert_eq!(unfolded.next_action, "unfolded");
        assert_eq!(unfolded.consumed_turns, vec!["turn:b"]);
        assert_eq!(
            unfolded.last_turn_id.as_deref(),
            Some("turn:b"),
            "a turn that reached a terminal is a usable previous business turn"
        );
        assert!(!unfolded.has_unsettled_attempts());

        let mut interrupted = goal();
        interrupted.continuation_attempts.push(reserved("turn:b"));
        assert!(interrupted.settle_unsettled_attempt("turn:b", false, "interrupted"));
        assert_eq!(interrupted.status, GoalStatus::Blocked);
        assert_eq!(interrupted.next_action, "interrupted");
        assert_eq!(interrupted.consumed_turns, vec!["turn:b"]);
        assert_eq!(
            interrupted.last_turn_id, None,
            "a turn with no terminal must not be named as the previous business turn"
        );
    }

    /// A second settlement writes nothing: the attempt is spent once, and a goal that already
    /// stopped keeps the reason it stopped with. A judged turn's verdict and evidence are not
    /// replaced — a turn nobody judged cannot retire or invent either.
    #[test]
    fn settling_the_same_attempt_twice_changes_nothing() {
        let mut goal = evaluator_goal();
        let digest = "sha256:tree";
        let mut first = turn("turn:a", digest);
        first.evidence = vec![proof("file", digest, true)];
        goal.fold_observation(first, true, Some(&review_pass("turn:a", digest)))
            .expect("turn a");
        let evidence: Vec<String> = goal
            .evidence
            .iter()
            .map(|item| item.evidence_ref.clone())
            .collect();
        let review = goal.last_review.clone();
        goal.status = GoalStatus::Active;
        goal.continuation_attempts.push(reserved("turn:b"));

        assert!(goal.settle_unsettled_attempt("turn:b", true, "first"));
        assert!(!goal.settle_unsettled_attempt("turn:b", true, "second"));
        assert_eq!(goal.next_action, "first");
        assert_eq!(goal.consumed_turns, vec!["turn:a", "turn:b"]);
        assert_eq!(
            goal.last_turn_id.as_deref(),
            Some("turn:a"),
            "the judged turn keeps the name it earned"
        );
        assert_eq!(
            goal.evidence
                .iter()
                .map(|item| item.evidence_ref.clone())
                .collect::<Vec<_>>(),
            evidence
        );
        assert_eq!(goal.last_review, review);
    }
}
