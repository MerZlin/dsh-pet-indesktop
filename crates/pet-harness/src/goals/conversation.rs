use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, TerminalState, Verdict};
use pet_kernel::ports::{BoxFut, VerificationOutcome, Verifier, VerifyContext};
use pet_kernel::{EventEnvelope, Identity};
use pet_loop::{DisplaySink, DisplayUpdate, TurnReport, TurnRequest};
use pet_rpc::{RpcCode, RpcFault};
use serde::Deserialize;
use serde_json::Value;

use super::runner::{goal_facts_digest, nobody_answered, proposes_completion, record_goal_blocks};
use super::service::workspace_digest;
use super::{
    check, Criterion, CriterionKind, GoalDecision, GoalService, GoalStatus, TurnObservation,
};
use crate::{FanoutDisplay, Harness};

#[derive(Default)]
pub(crate) struct GoalClaims(Arc<Mutex<BTreeSet<String>>>);

pub(crate) struct GoalClaim(Arc<Mutex<BTreeSet<String>>>, String);

impl GoalClaims {
    pub(crate) fn take(&self, goal_id: &str) -> Result<GoalClaim, String> {
        if !self
            .0
            .lock()
            .expect("goal claim lock")
            .insert(goal_id.into())
        {
            return Err("a turn already owns this goal".into());
        }
        Ok(GoalClaim(Arc::clone(&self.0), goal_id.into()))
    }
}

impl Drop for GoalClaim {
    fn drop(&mut self) {
        self.0.lock().expect("goal claim lock").remove(&self.1);
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct Continuation {
    goal_id: String,
    expected_revision: u64,
}

impl Continuation {
    pub(crate) fn parse(payload: &Value) -> Result<Option<Self>, RpcFault> {
        let invalid = |message| RpcFault::new(RpcCode::InvalidParams, message);
        let Some(value) = payload.get("goalContinuation") else {
            return Ok(None);
        };
        if payload.get("verification").is_some()
            || payload.get("budgetTopUp").is_some()
            || payload["planMode"] == true
            || payload["intentKind"]
                .as_str()
                .is_some_and(|kind| kind != "user_message")
        {
            return Err(invalid(
                "goal continuation requires a new execution turn with goal-owned criteria and budget",
            ));
        }
        let spec: Self = serde_json::from_value(value.clone())
            .map_err(|_| invalid("goalContinuation needs goalId and expectedRevision"))?;
        if !spec.goal_id.starts_with("goal:") || spec.expected_revision == 0 {
            return Err(invalid("invalid goal continuation identity"));
        }
        Ok(Some(spec))
    }

    pub(crate) fn admit(
        self,
        harness: &Harness,
        request: &mut TurnRequest,
    ) -> Result<GoalTurn, RpcFault> {
        self.admit_inner(harness, request)
            .map_err(|reason| RpcFault::new(RpcCode::InvalidParams, reason))
    }

    fn admit_inner(self, harness: &Harness, request: &mut TurnRequest) -> Result<GoalTurn, String> {
        let claim = harness.inner.goal_claims.take(&self.goal_id)?;
        let service = harness.goal_service();
        let (revision, mut goal) = service.read(&self.goal_id)?.ok_or("unknown goal")?;
        if revision != self.expected_revision || goal.workspace_id != harness.config().workspace_id
        {
            return Err("goal revision or workspace changed; reload before retrying".into());
        }
        // A continuation is **not** a person resuming: it may only continue an active goal.
        // A paused goal is resumed by the explicit `goal.resume` RPC (or a model's
        // `goal.update(active)`), never as a side effect of the next automatic turn.
        if goal.status != GoalStatus::Active {
            return Err(goal.next_action);
        }
        if goal.has_unsettled_attempts() {
            return Err(
                "a previous continuation has not settled; reconcile it before continuing".into(),
            );
        }
        // `resume` used to turn an exhausted goal into Paused as a side effect. It is not
        // called here any more, so the admission names the exhaustion itself.
        if goal.exhausted() {
            return Err(
                "budget exceeded; resume with a larger budget to keep this goal's evidence".into(),
            );
        }
        goal.last_decision = GoalDecision::Continue;
        let attempt = goal.consumed_turns.len() as u64 + 1;
        // A goal continuation is a goal work turn, the first one included. The ordinary
        // discussion turn that created the goal is not a goal turn at all; the moment the page
        // asks the goal to work, that turn is bought from the same counter the runner uses.
        // `resume` above already turns an exhausted goal into `Paused`, so this check is the
        // explicit second half: it names the budget instead of leaving the page to read a
        // pause sentence.
        if goal
            .budget
            .max_continuations
            .is_some_and(|max| goal.budget_spent.continuations >= max)
        {
            return Err("goal continuation budget is exhausted".into());
        }
        let turn_id = request.identity.turn_id.clone().ok_or("missing turn")?;
        // Every goal turn restates the goal and the acceptance it is judged against, verbatim,
        // above the conversation. The scheduler writes those blocks in `run_goal_inner`; an
        // ordinary `session.submit` continuation — the path a person's page takes — never
        // reaches that runner, so it was the one goal turn without them. Admission is where
        // this turn becomes a goal turn, and the identity is the session's own branch, which is
        // the branch the assembler reads.
        record_goal_blocks(harness.store(), &request.identity, &goal, revision)?;
        let now = pet_kernel::time::now_epoch_millis().min(u128::from(u64::MAX)) as u64;
        goal.continuation_attempts
            .push(super::fold::ContinuationAttempt {
                turn_id: turn_id.clone(),
                backoff_ms: 0,
                not_before_ms: now,
                started_at_ms: now,
            });
        // Reserved before the turn runs and recorded in `continuation_attempts`, exactly like
        // the runner: the fold will not count this turn again.
        goal.budget_spent.continuations = goal.budget_spent.continuations.saturating_add(1);
        let remaining_ms = goal
            .budget
            .max_active_ms
            .map(|max| max.saturating_sub(goal.budget_spent.active_ms));
        let checks = goal
            .acceptance
            .criteria
            .iter()
            .filter(|c| c.kind == CriterionKind::Check)
            .cloned()
            .collect::<Vec<_>>();
        let verifier = if checks.is_empty() {
            None
        } else {
            // This spec triggers the existing turn verifier; its command is not client-supplied.
            request.verification = Some(check::spec(&checks[0], &harness.config().workspace)?);
            Some(Arc::new(GoalVerifier {
                checks,
                results: Mutex::new(None),
            }))
        };
        let criterion_revision = goal.revision;
        service.save_with_turn_start(
            goal,
            Some(revision),
            &format!("goal-start:{}:{turn_id}", self.goal_id),
            &turn_id,
            &request.identity.session_id,
            &request.identity.branch_id,
            Some(&request.submission_id),
        )?;
        Ok(GoalTurn {
            service,
            goal_id: self.goal_id,
            criterion_revision,
            attempt,
            remaining_ms,
            verifier,
            _claim: claim,
        })
    }
}

pub(crate) struct GoalTurn {
    service: GoalService,
    goal_id: String,
    criterion_revision: u64,
    attempt: u64,
    remaining_ms: Option<u64>,
    verifier: Option<Arc<GoalVerifier>>,
    _claim: GoalClaim,
}

impl GoalTurn {
    pub(crate) fn runner(
        &self,
        harness: &Harness,
        identity: &Identity,
    ) -> Result<pet_loop::TurnRunner, String> {
        let runner = harness.goal_runner(identity, &self.goal_id, self.remaining_ms)?;
        Ok(match &self.verifier {
            Some(verifier) => {
                runner.with_command_verifier(Arc::clone(verifier) as Arc<dyn Verifier>)
            }
            None => runner,
        })
    }

    pub(crate) async fn finish(
        &self,
        harness: &Harness,
        identity: &Identity,
        report: &TurnReport,
        turn_cancel: pet_kernel::CancelToken,
    ) -> Result<(), String> {
        let (revision, mut goal) = self.service.read(&self.goal_id)?.ok_or("unknown goal")?;
        if goal.status != GoalStatus::Active || goal.revision != self.criterion_revision {
            return Ok(());
        }
        if !report.execution_quiescent
            || report.side_effect_unknown
            || report.terminal_state == TerminalState::Cancelled
        {
            goal.budget_spent.active_ms =
                goal.budget_spent.active_ms.saturating_add(report.active_ms);
            goal.last_turn_id = Some(report.turn_id.clone());
            goal.consumed_turns.push(report.turn_id.clone());
            let (status, decision, reason) = if report.terminal_state == TerminalState::Cancelled {
                (GoalStatus::Paused, GoalDecision::Pause, "续作已停止")
            } else {
                (
                    GoalStatus::Blocked,
                    GoalDecision::Blocked,
                    "续作的执行结果需要核对",
                )
            };
            goal.status = status;
            goal.last_decision = decision;
            goal.next_action = reason.into();
            return self.service.save(
                goal,
                Some(revision),
                &format!("goal-stopped:{}:{}", self.goal_id, report.turn_id),
            );
        }
        let workspace = &harness.config().workspace;
        let state = self.service.workspace_state(workspace)?;
        let digest = state.digest;
        let content_digest = state.content_digest;
        let checks = self
            .verifier
            .as_ref()
            .and_then(|v| v.results.lock().expect("goal evidence lock").take())
            .filter(|(checked_digest, _)| checked_digest == &digest)
            .map(|(_, outcomes)| outcomes)
            .unwrap_or_default();
        let observation = TurnObservation {
            turn_id: report.turn_id.clone(),
            attempt: self.attempt,
            workspace_digest: digest.clone(),
            content_digest,
            action_digest: pet_kernel::canonical::sha256_digest(report.answer.as_bytes()),
            artifact_digest: digest.clone(),
            new_facts_digest: goal_facts_digest(harness.store(), identity, &report.answer, &digest),
            work_requests: 0,
            active_ms: report.active_ms,
            waiting_user: nobody_answered(harness.store(), identity, &report.turn_id) > 0,
            blocked: false,
            model_done: proposes_completion(&report.answer),
            evidence: vec![],
        };
        let review = match super::review::requests(harness.store(), identity, report)?
            .remove(&self.goal_id)
        {
            Some(criterion_revision) => Some(
                super::review::independent(
                    harness,
                    identity,
                    &digest,
                    super::review::ReviewAsk {
                        goal: &goal,
                        criterion_revision,
                        parent_turn_id: &report.turn_id,
                        count_turn: true,
                        judge: goal.acceptance.judge,
                        // The continuation's own stop token, captured before its terminal: a
                        // lookup here would find the claim sealed (and possibly replaced) and
                        // hand this review a token nobody signals. The continuation pauses
                        // rather than cancels, which is the page's own semantics for a stopped
                        // continuation.
                        cancel: turn_cancel.clone(),
                        stopped: super::review::ReviewStop::Pause,
                    },
                )
                .await?,
            ),
            // A goal the host handed to the independent evaluator — or a Local goal whose
            // current revision already entered an effective coverage review — does not fall
            // back to skipping the review when the producer never asked: the request is
            // started here, against the tree this turn left, under the goal's declared judge,
            // exactly as the goal runner does. A goal whose required remainder is only
            // attestations has nothing to send.
            None if goal.review_coverage_required() => Some(
                super::review::independent(
                    harness,
                    identity,
                    &digest,
                    super::review::ReviewAsk {
                        goal: &goal,
                        criterion_revision: goal.revision,
                        parent_turn_id: &report.turn_id,
                        count_turn: true,
                        judge: goal.acceptance.judge,
                        cancel: turn_cancel.clone(),
                        stopped: super::review::ReviewStop::Pause,
                    },
                )
                .await?,
            ),
            None => None,
        };
        self.service
            .judge_observation(
                &self.goal_id,
                observation,
                workspace,
                identity,
                Some(digest.as_str()),
                Some(checks),
                review,
            )
            .await
            .map(|_| ())
    }
}

type CheckResults = (String, BTreeMap<String, Value>);

struct GoalVerifier {
    checks: Vec<Criterion>,
    results: Mutex<Option<CheckResults>>,
}

impl Verifier for GoalVerifier {
    fn verify<'a>(&'a self, ctx: VerifyContext) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        Box::pin(async move {
            *self.results.lock().expect("goal evidence lock") = None;
            let digest = workspace_digest(&ctx.workspace_root)?;
            let mut outcomes = BTreeMap::new();
            let mut representative = None;
            for (index, criterion) in self.checks.iter().enumerate() {
                let mut outcome = check::run(
                    criterion,
                    &ctx.workspace_root,
                    &ctx.target,
                    format!("{}-check-{}", ctx.verification_id, index + 1),
                    ctx.cancel.clone(),
                )
                .await?;
                outcomes.insert(criterion.id.clone(), check::evidence(&outcome));
                outcome.result["verificationId"] = Value::String(ctx.verification_id.clone());
                outcome.result_digest = pet_kernel::canonical::payload_digest(&outcome.result)
                    .map_err(|error| error.to_string())?;
                if representative
                    .as_ref()
                    .is_none_or(|prior: &VerificationOutcome| {
                        prior.verdict == Verdict::Verified
                            || outcome.verdict == Verdict::Inconclusive
                    })
                {
                    representative = Some(outcome);
                }
            }
            if workspace_digest(&ctx.workspace_root)? != digest {
                return Err("workspace changed during goal verification".into());
            }
            *self.results.lock().expect("goal evidence lock") = Some((digest, outcomes));
            representative.ok_or("goal has no check criteria".into())
        })
    }
}

pub(crate) struct GoalDisplay {
    pub(crate) display: FanoutDisplay,
    deferred: Mutex<Vec<EventEnvelope>>,
}

impl GoalDisplay {
    pub(crate) fn new(harness: Harness, goal_attempt: bool) -> Self {
        Self {
            display: FanoutDisplay {
                harness,
                goal_attempt,
            },
            deferred: Mutex::new(vec![]),
        }
    }

    pub(crate) fn flush(&self) {
        for event in std::mem::take(&mut *self.deferred.lock().expect("goal event lock")) {
            self.display.durable(&event);
        }
    }
}

impl DisplaySink for GoalDisplay {
    fn owner_stop_unconfirmed(&self, identity: &Identity) {
        self.display.owner_stop_unconfirmed(identity);
    }

    fn display(&self, update: DisplayUpdate<'_>) {
        self.display.display(update);
    }

    fn diagnostic(&self, identity: &Identity, kind: &str, note: &str) {
        self.display.diagnostic(identity, kind, note);
    }

    fn durable(&self, event: &EventEnvelope) {
        // The panel reads goal progress as it consumes the terminal. The store may already
        // contain that terminal, but its live fan-out must follow the goal's own fold.
        let mut deferred = self.deferred.lock().expect("goal event lock");
        if event.category == Category::TurnTerminal || !deferred.is_empty() {
            deferred.push(event.clone());
        } else {
            self.display.durable(event);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Continuation;
    use crate::goals::{AcceptanceSpec, GoalBudget, GoalRecord, GoalService, GoalStatus};
    use crate::{Harness, HarnessConfig};
    use serde_json::json;

    fn harness(label: &str) -> (std::path::PathBuf, Harness) {
        let root = std::env::temp_dir().join(format!(
            "pet-goal-continuation-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(root.join("workspace")).unwrap();
        let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
        config.workspace_id = "workspace:continuation".into();
        let harness = Harness::open(config).unwrap();
        (root, harness)
    }

    fn save_goal(harness: &Harness, max_continuations: Option<u64>) -> String {
        let acceptance: AcceptanceSpec = serde_json::from_value(json!({
            "mode": "all",
            "criteria": [{
                "id": "check:pass",
                "statement": "the workspace is intact",
                "required": true,
                "kind": "check",
                "evidence": {
                    "command": if cfg!(windows) {
                        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit 0"])
                    } else {
                        json!(["/bin/sh", "-c", "exit 0"])
                    },
                    "cwd": ".",
                    "timeoutMs": 5000,
                    "maxOutputBytes": 4096,
                    "expectedExit": 0
                },
                "independence": "machine"
            }]
        }))
        .unwrap();
        let goal = GoalRecord::create(
            "goal:zero",
            "keep going",
            &harness.config().workspace_id,
            "config:continuation",
            acceptance,
            GoalBudget {
                max_continuations,
                ..GoalBudget::default()
            },
            true,
        )
        .unwrap();
        GoalService::new(harness.store().clone())
            .save(goal, None, "mutation:create")
            .unwrap();
        "goal:zero".into()
    }

    fn request(harness: &Harness, turn: &str, submission: &str) -> crate::TurnRequest {
        let identity = harness.instance_identity().with_turn(turn);
        harness
            .turn_request(
                &identity,
                submission,
                &json!({"text": "continue the goal", "sourceKind": "ui"}),
            )
            .unwrap()
    }

    fn revision(harness: &Harness, id: &str) -> u64 {
        GoalService::new(harness.store().clone())
            .read(id)
            .unwrap()
            .unwrap()
            .0
    }

    /// A goal continuation is the first goal work turn, and it is bought from the same
    /// counter: one continuation buys exactly one page turn, zero buys none.
    #[tokio::test]
    async fn a_goal_continuation_is_the_first_goal_work_turn() {
        let (root, harness) = harness("count-one");
        let goal_id = save_goal(&harness, Some(1));

        let mut first = request(&harness, "turn:ui-1", "submission:goal-count-1");
        let admitted = Continuation {
            goal_id: goal_id.clone(),
            expected_revision: revision(&harness, &goal_id),
        }
        .admit(&harness, &mut first);
        if let Err(error) = &admitted {
            panic!(
                "one continuation buys the first goal turn: {}",
                error.message
            );
        }
        drop(admitted);
        let (_, saved) = GoalService::new(harness.store().clone())
            .read(&goal_id)
            .unwrap()
            .unwrap();
        assert_eq!(
            saved.budget_spent.continuations, 1,
            "the first goal turn counts, exactly like the runner's first hop"
        );
        assert_eq!(
            saved.continuation_attempts.len(),
            1,
            "the reservation is recorded before the turn runs"
        );
        assert!(
            saved.consumed_turns.is_empty(),
            "nothing is consumed until the turn actually runs"
        );

        let mut second = request(&harness, "turn:ui-2", "submission:goal-count-2");
        let refused = Continuation {
            goal_id: goal_id.clone(),
            expected_revision: revision(&harness, &goal_id),
        }
        .admit(&harness, &mut second);
        assert!(
            refused.is_err(),
            "one continuation buys one turn, so the second page turn is refused"
        );

        let _ = std::fs::remove_dir_all(root);
    }

    #[tokio::test]
    async fn an_unsettled_reservation_refuses_a_second_continuation_instead_of_double_charging() {
        let (root, harness) = harness("unsettled");
        let goal_id = save_goal(&harness, None);
        let mut first = request(&harness, "turn:ui-1", "submission:first");
        Continuation {
            goal_id: goal_id.clone(),
            expected_revision: revision(&harness, &goal_id),
        }
        .admit(&harness, &mut first)
        .unwrap();
        let mut second = request(&harness, "turn:ui-2", "submission:second");
        let refused = Continuation {
            goal_id: goal_id.clone(),
            expected_revision: revision(&harness, &goal_id),
        }
        .admit(&harness, &mut second);
        let reason = refused
            .err()
            .expect("a second admission must be refused")
            .message;
        assert!(reason.contains("has not settled"), "{reason}");
        let service = GoalService::new(harness.store().clone());
        let (row_revision, mut saved) = service.read(&goal_id).unwrap().unwrap();
        assert_eq!(saved.budget_spent.continuations, 1);
        assert_eq!(saved.continuation_attempts.len(), 1);

        // A person's explicit resume settles the reservation; the next admission is legal.
        saved.resume().unwrap();
        service
            .save(saved, Some(row_revision), "mutation:user-resume")
            .unwrap();
        let mut third = request(&harness, "turn:ui-3", "submission:third");
        Continuation {
            goal_id: goal_id.clone(),
            expected_revision: revision(&harness, &goal_id),
        }
        .admit(&harness, &mut third)
        .expect("resume settles the reservation");
        let _ = std::fs::remove_dir_all(root);
    }

    #[tokio::test]
    async fn a_zero_continuation_budget_buys_no_goal_work_turn() {
        let (root, harness) = harness("zero");
        let goal_id = save_goal(&harness, Some(0));

        let mut first = request(&harness, "turn:ui-1", "submission:goal-zero-1");
        let refused = Continuation {
            goal_id: goal_id.clone(),
            expected_revision: revision(&harness, &goal_id),
        }
        .admit(&harness, &mut first);
        let message = match refused {
            Ok(_) => panic!("zero buys no goal turn"),
            Err(error) => error.message,
        };
        assert!(
            message.contains("budget"),
            "the refusal names the budget: {message}"
        );
        let (_, saved) = GoalService::new(harness.store().clone())
            .read(&goal_id)
            .unwrap()
            .unwrap();
        assert_eq!(saved.budget_spent.continuations, 0);
        assert!(saved.consumed_turns.is_empty());
        assert!(saved.continuation_attempts.is_empty());

        let _ = std::fs::remove_dir_all(root);
    }

    fn observation(turn_id: &str, action: &str) -> crate::goals::TurnObservation {
        crate::goals::TurnObservation {
            turn_id: turn_id.into(),
            attempt: 1,
            workspace_digest: "workspace:unchanged".into(),
            content_digest: "workspace:unchanged".into(),
            action_digest: action.into(),
            artifact_digest: "workspace:unchanged".into(),
            new_facts_digest: "facts:unchanged".into(),
            work_requests: 0,
            active_ms: 1,
            waiting_user: false,
            blocked: false,
            model_done: false,
            evidence: vec![],
        }
    }

    /// A UI continuation is not a person deciding to start over. Five repeating states plus
    /// this turn are six, and the engine has to stop; `admit` clearing the window made the
    /// alternating A/B cycle run forever through the page's automatic path.
    #[tokio::test]
    async fn automatic_continuations_keep_the_stagnation_window_and_stop_a_cycle() {
        let (root, harness) = harness("stagnation-ui");
        let goal_id = save_goal(&harness, None);
        let service = GoalService::new(harness.store().clone());
        let mut paused = None;
        for index in 0..8 {
            let (revision, goal) = service.read(&goal_id).unwrap().unwrap();
            if goal.status != crate::goals::GoalStatus::Active {
                paused = Some(goal);
                break;
            }
            let mut request = request(
                &harness,
                &format!("turn:ui-stagnation-{index}"),
                &format!("submission:stagnation-{index}"),
            );
            Continuation {
                goal_id: goal_id.clone(),
                expected_revision: revision,
            }
            .admit(&harness, &mut request)
            .unwrap();
            let (revision, mut goal) = service.read(&goal_id).unwrap().unwrap();
            goal.finish_turn(observation(
                &format!("turn:ui-stagnation-{index}"),
                if index % 2 == 0 {
                    "answer A"
                } else {
                    "answer B"
                },
            ))
            .unwrap();
            service
                .save(
                    goal,
                    Some(revision),
                    &format!("mutation:finish-stagnation-{index}"),
                )
                .unwrap();
        }
        let (_, goal) = service.read(&goal_id).unwrap().unwrap();
        assert_eq!(
            goal.status,
            crate::goals::GoalStatus::Paused,
            "the automatic path must stop a repeating A/B cycle: {:?} idle={} window={:?}",
            goal.status,
            goal.idle_turns,
            goal.progress_window
        );
        assert!(
            goal.idle_turns >= goal.stagnation_repeats(),
            "the window was cleared by an automatic continuation: idle={} window={:?}",
            goal.idle_turns,
            goal.progress_window
        );
        drop(paused);
        let _ = std::fs::remove_dir_all(root);
    }

    #[tokio::test]
    async fn an_unbounded_budget_counts_every_goal_work_turn() {
        let (root, harness) = harness("unbounded");
        let goal_id = save_goal(&harness, None);
        for (index, turn) in ["turn:ui-1", "turn:ui-2", "turn:ui-3"].iter().enumerate() {
            let mut next = request(
                &harness,
                turn,
                &format!("submission:goal-unbounded-{index}"),
            );
            if let Err(error) = (Continuation {
                goal_id: goal_id.clone(),
                expected_revision: revision(&harness, &goal_id),
            })
            .admit(&harness, &mut next)
            {
                panic!(
                    "an unbounded goal must keep buying turns: {}",
                    error.message
                );
            }
            // The real turn settles this reservation when it folds. This test is about
            // the budget count, so it marks the admitted turn settled before the next
            // continuation; an unsettled reservation is deliberately refused above.
            let service = GoalService::new(harness.store().clone());
            let (current, mut goal) = service.read(&goal_id).unwrap().unwrap();
            goal.consumed_turns.push((*turn).to_string());
            service
                .save(goal, Some(current), &format!("mutation:settle-{index}"))
                .unwrap();
        }
        let (_, saved) = GoalService::new(harness.store().clone())
            .read(&goal_id)
            .unwrap()
            .unwrap();
        assert_eq!(
            saved.budget_spent.continuations, 3,
            "three goal work turns, three continuations"
        );

        let _ = std::fs::remove_dir_all(root);
    }

    /// One continuation fixture: the store, the reviewer role, and the goal the page continues.
    struct ContinuationFixture {
        root: std::path::PathBuf,
        harness: crate::Harness,
        goal_id: String,
        identity: pet_kernel::Identity,
    }

    /// A continuation turn's own reviewer endpoint.
    ///
    /// `Some(answer)` answers once with that verdict; `None` holds the request open and reports
    /// the moment it arrived, so a stop can be sent while the review is waiting.
    fn reviewer_endpoint(
        answer: Option<&str>,
    ) -> (
        String,
        std::sync::mpsc::Receiver<()>,
        std::thread::JoinHandle<()>,
    ) {
        use std::io::Write;
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("reviewer endpoint");
        let endpoint = format!("http://{}/v1", listener.local_addr().unwrap());
        let (asked, asked_rx) = std::sync::mpsc::channel();
        let body = answer.map(|answer| {
            let payload = json!({"verdict": answer, "evidence": "the material was read in full"});
            format!(
                "data: {}\n\ndata: {}\n\ndata: [DONE]\n\n",
                json!({"choices":[{"index":0,"delta":{"content":payload.to_string()}}]}),
                json!({"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}),
            )
        });
        let handle = std::thread::spawn(move || {
            use std::io::Read;
            let (mut stream, _) = listener.accept().expect("reviewer request");
            let mut request = Vec::new();
            let mut chunk = [0u8; 4096];
            loop {
                let count = stream.read(&mut chunk).expect("read the reviewer request");
                if count == 0 {
                    return;
                }
                request.extend_from_slice(&chunk[..count]);
                if request.windows(4).any(|window| window == b"\r\n\r\n") {
                    break;
                }
            }
            let header_end = request
                .windows(4)
                .position(|window| window == b"\r\n\r\n")
                .unwrap()
                + 4;
            let content_length = String::from_utf8_lossy(&request[..header_end])
                .lines()
                .find_map(|line| {
                    line.to_ascii_lowercase()
                        .strip_prefix("content-length:")
                        .and_then(|value| value.trim().parse::<usize>().ok())
                })
                .unwrap_or(0);
            while request.len() < header_end + content_length {
                let count = stream.read(&mut chunk).expect("read the reviewer body");
                if count == 0 {
                    break;
                }
                request.extend_from_slice(&chunk[..count]);
            }
            let _ = asked.send(());
            match body {
                Some(body) => {
                    write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n{body}"
                    )
                    .expect("write the reviewer answer");
                }
                None => {
                    // Hold the answer until the stopped client drops the connection.
                    let mut sink = [0u8; 256];
                    let _ = stream.read(&mut sink);
                }
            }
        });
        (endpoint, asked_rx, handle)
    }

    fn continuation_fixture(label: &str, endpoint: &str, submit: bool) -> ContinuationFixture {
        use crate::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
        use crate::{Harness, HarnessConfig};
        use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
        use std::sync::Arc;

        let root = std::env::temp_dir().join(format!(
            "pet-goal-continuation-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).unwrap();
        let mut config = HarnessConfig::new(root.join("store"), &workspace);
        config.workspace_id = "workspace:continuation-review".into();
        config.workflow = crate::ApprovalPolicy::Allow;
        // `fs.write` and `goal.update` are side-effecting tools; the broker below allows them.
        config.loop_config.mode = pet_kernel::ports::PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        let mut turns = Vec::new();
        if submit {
            turns.push(ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": "goal:continuation-review", "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]));
        }
        turns.push(ScriptedTurn::text("The report is ready."));
        let provider = Arc::new(ScriptedProvider::new(Script::new(turns)));
        let harness = Harness::open(config).unwrap().with_provider(provider);

        // The reviewer role, exactly as a deployment configures it.
        let connection = "conn:continuation-review";
        let key_name = crate::provider_factory::credential_env_name(connection);
        std::env::set_var(&key_name, "reviewer-test-key");
        let config_service = ConfigService::new(harness.store().clone());
        let document = json!({
            "connections": [{
                "connectionId": connection,
                "label": "reviewer",
                "protocol": "openai_chat",
                "baseUrl": endpoint,
                "credentialRef": "reviewer-test",
                "models": [{"id":"reviewer-model", "facts": {
                    "contextWindow":{"value":32768,"source":"user"},
                    "maxOutputTokens":{"value":4096,"source":"user"},
                    "toolCalling":{"state":"supported","source":"user"}
                }}]
            }],
            "assistantModelRef":{"connectionId":connection,"modelId":"reviewer-model"},
            "sessionModelRefs":{},
            "fishSchool":{"enabled":true,"roles":[{
                "roleId":"reviewer","name":"Reviewer","kind":"reviewer",
                "modelRef":{"connectionId":connection,"modelId":"reviewer-model"},
                "enabled":true,"instructions":"review independently"
            }]}
        });
        let current = config_service
            .get(ConfigService::CONNECTIONS)
            .expect("read config");
        let reply = config_service
            .patch(
                PatchRequest {
                    namespace: ConfigService::CONNECTIONS.into(),
                    expected_revision: current.map(|row| row.revision),
                    patch: document,
                    mutation_id: "mutation:continuation-review".into(),
                },
                &LiveState::idle(),
            )
            .expect("save reviewer config");
        assert!(matches!(reply, PatchReply::Committed(_)));

        // A pinned rubric is the material the evaluator reads; its verdict is the criterion's
        // proof, exactly as an artifact would be for a file-based goal.
        let rubric = harness
            .store()
            .put_blob(b"The report must state what was delivered and why.")
            .expect("the rubric is durable");
        let acceptance: AcceptanceSpec = serde_json::from_value(json!({
            "mode": "all",
            "judge": "evaluator",
            "criteria": [{
                "id": "quality",
                "statement": "the report answers the request",
                "required": true,
                "kind": "rubric",
                "evidence": {
                    "rubricRef": format!("blob:{}", rubric.digest),
                    "judgeRef": "judge:test",
                    "rubricSha": rubric.digest,
                },
                "independence": "machine",
            }],
        }))
        .expect("acceptance");
        let goal = GoalRecord::create(
            "goal:continuation-review",
            "deliver the report",
            "workspace:continuation-review",
            "config:continuation-review",
            acceptance,
            GoalBudget {
                max_continuations: Some(2),
                ..GoalBudget::default()
            },
            true,
        )
        .expect("goal");
        GoalService::new(harness.store().clone())
            .save(goal, None, "create:continuation-review")
            .unwrap();
        ContinuationFixture {
            root,
            harness: harness.clone(),
            goal_id: "goal:continuation-review".into(),
            identity: harness
                .instance_identity()
                .with_turn("turn:continuation-review"),
        }
    }

    /// Runs one continuation turn through the real entry points and finishes it.
    fn run_continuation(
        fixture: &ContinuationFixture,
        cancel: pet_kernel::CancelToken,
    ) -> tokio::task::JoinHandle<Result<(), String>> {
        use pet_loop::{
            ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl,
        };
        use std::sync::Arc;

        let harness = fixture.harness.clone();
        let identity = fixture.identity.clone();
        let goal_id = fixture.goal_id.clone();
        tokio::spawn(async move {
            let payload = json!({"text": "continue the goal", "sourceKind": "ui"});
            let mut request = harness
                .turn_request(&identity, "submission:continuation-review", &payload)
                .expect("request");
            // The turn may only run once its intent owns an admitted acceptance.
            let dedup =
                pet_kernel::DedupKey::from_identity(&identity, "submission:continuation-review");
            request.receipt = match harness
                .store()
                .accept_submission(
                    &dedup,
                    &payload,
                    &pet_store::derive_receipt_id(&dedup),
                    None,
                )
                .expect("the submission is accepted")
            {
                pet_kernel::AcceptOutcome::New(receipt)
                | pet_kernel::AcceptOutcome::Duplicate(receipt) => receipt,
                pet_kernel::AcceptOutcome::Conflict { .. } => panic!("submission conflict"),
            };
            let steering = Arc::new(SharedSteering::new());
            let turn_id = identity.turn_id.clone().expect("the turn names itself");
            {
                let key = format!("{}:{}", identity.session_id, identity.branch_id);
                let mut running = harness.inner.settlement.branch(&key);
                running.install(crate::settlement::RunningTurn::new(
                    turn_id,
                    cancel.clone(),
                    Some(Arc::clone(&steering)),
                    None,
                ));
            }
            let expected_revision = GoalService::new(harness.store().clone())
                .read(&goal_id)
                .expect("read")
                .expect("goal")
                .0;
            let turn = Continuation {
                goal_id: goal_id.clone(),
                expected_revision,
            }
            .admit(&harness, &mut request)
            .expect("the continuation is admitted");
            let runner = turn.runner(&harness, &identity).expect("runner");
            let commit = harness.inner.settlement.commit_port(&identity);
            // The token the claim was installed with: the review must inherit this one, or the
            // stop this fixture sends reaches the turn and not the reviewer it started.
            let turn_cancel = cancel.clone();
            let control = TurnControl {
                cancel,
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering,
            };
            let report = runner
                .run_turn_with_commit(request, control, None, None, Some(&commit))
                .await
                .expect("the continuation turn runs");
            // The deployment's publisher makes the turn visible; `finish` reads the published
            // records to find the review the producer asked for.
            let through = harness
                .store()
                .durable_high_watermark(&identity.session_id, &identity.branch_id)
                .expect("watermark");
            harness
                .store()
                .publish_through(&identity.session_id, &identity.branch_id, through)
                .expect("publish");
            turn.finish(&harness, &identity, &report, turn_cancel).await
        })
    }

    /// A continued goal's review is started with the **continuation's own** stop token.
    ///
    /// The page path used to hand `independent` a fresh token, so the user's stop could not
    /// reach the reviewer it started. Here the stop lands while the reviewer is still waiting:
    /// the review must end `unknown`, the goal must take the continuation's stop semantics
    /// (`paused`), and the DONE it never got must not be left as a reusable pass.
    #[tokio::test(flavor = "multi_thread")]
    async fn a_stopped_continuation_review_pauses_the_goal_and_keeps_no_pass() {
        let (endpoint, asked, reviewer) = reviewer_endpoint(None);
        let fixture = continuation_fixture("stopped-review", &endpoint, true);
        let cancel = pet_kernel::CancelToken::new();
        let run = run_continuation(&fixture, cancel.clone());
        asked
            .recv_timeout(std::time::Duration::from_secs(60))
            .expect("the reviewer was asked");
        cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        tokio::time::timeout(std::time::Duration::from_secs(60), run)
            .await
            .expect("the stopped continuation returns instead of waiting out the reviewer")
            .expect("the continuation task did not panic")
            .expect("the continuation finishes with its review stopped");

        let (_, goal) = GoalService::new(fixture.harness.store().clone())
            .read(&fixture.goal_id)
            .expect("read")
            .expect("goal");
        assert_eq!(
            goal.status,
            GoalStatus::Paused,
            "the continuation's stop semantics decide the status: {}",
            goal.next_action
        );
        assert!(
            goal.last_review.is_none(),
            "the review that never answered left no pass behind"
        );
        assert!(
            goal.evidence.iter().all(|item| !item.passed),
            "a stopped continuation's evidence is not a judged result: {:?}",
            goal.evidence
        );
        reviewer.join().expect("the reviewer thread finished");
        let _ = std::fs::remove_dir_all(&fixture.root);
    }

    /// A continuation that never submitted for review is still reviewed: the acceptance names
    /// the evaluator, so the request is started here exactly as the goal runner does it.
    ///
    /// Red before the fix: no request meant `review=None`, the gate kept the goal `active`, and
    /// no verdict was ever asked for — the page could continue forever without a verdict.
    #[tokio::test(flavor = "multi_thread")]
    async fn a_continuation_that_did_not_submit_still_gets_a_verdict() {
        for (label, answer, verdict, completes) in [
            ("no-submit-done", "DONE", "done", true),
            ("no-submit-continue", "CONTINUE", "continue", false),
        ] {
            let (endpoint, asked, reviewer) = reviewer_endpoint(Some(answer));
            let fixture = continuation_fixture(label, &endpoint, false);
            let run = run_continuation(&fixture, pet_kernel::CancelToken::new());
            asked
                .recv_timeout(std::time::Duration::from_secs(60))
                .expect("the reviewer was asked even though the producer never submitted");
            tokio::time::timeout(std::time::Duration::from_secs(60), run)
                .await
                .expect("the continuation returns")
                .expect("the continuation task did not panic")
                .expect("the continuation finishes");
            let (_, goal) = GoalService::new(fixture.harness.store().clone())
                .read(&fixture.goal_id)
                .expect("read")
                .expect("goal");
            assert_eq!(
                goal.status == GoalStatus::Completed,
                completes,
                "{label}: the verdict decides, not the missing submit: {}",
                goal.next_action
            );
            let reviewed = goal.last_review.as_ref().expect("a verdict is on record");
            assert_eq!(
                reviewed.verdict.as_str(),
                if completes { "pass" } else { "fail" },
                "{label}"
            );
            let bindings = fixture
                .harness
                .store()
                .task_evaluator_bindings("turn:continuation-review")
                .expect("bindings");
            assert_eq!(bindings.len(), 1, "{label}: one review");
            assert_eq!(bindings[0].state, "settled", "{label}");
            assert_eq!(bindings[0].verdict.as_deref(), Some(verdict), "{label}");
            reviewer.join().expect("the reviewer thread finished");
            let _ = std::fs::remove_dir_all(&fixture.root);
        }
    }
}
