use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, TerminalState, Verdict};
use pet_kernel::ports::{BoxFut, VerificationOutcome, Verifier, VerifyContext};
use pet_kernel::{EventEnvelope, Identity};
use pet_loop::{DisplaySink, DisplayUpdate, TurnReport, TurnRequest};
use pet_rpc::{RpcCode, RpcFault};
use serde::Deserialize;
use serde_json::Value;

use super::runner::{goal_facts_digest, nobody_answered, proposes_completion};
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
        let digest = self.service.workspace_state(workspace)?.digest;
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
        let review = super::review::requests(harness.store(), identity, report)?
            .remove(&self.goal_id)
            .map(|criterion_revision| super::review::ReviewRequest {
                criterion_revision,
                count_turn: true,
            });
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
    use crate::goals::{AcceptanceSpec, GoalBudget, GoalRecord, GoalService};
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
            goal.idle_turns >= crate::goals::fold::STAGNATION_TURNS,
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
}
