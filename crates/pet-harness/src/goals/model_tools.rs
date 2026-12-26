use std::sync::Arc;

use pet_kernel::event::Category;
use pet_kernel::ports::{ToolContext, ToolRegistry};
use pet_kernel::DedupKey;
use pet_store::Store;
use pet_tools::goal::{GoalAction, GoalChange, GoalControl, NewGoal};
use serde_json::{json, Value};

use super::acceptance::AcceptanceMode;
use super::fold::GoalCreator;
use super::{
    AcceptanceSpec, Criterion, CriterionKind, GoalBudget, GoalDecision, GoalRecord, GoalService,
    GoalStatus, Independence,
};

const MODEL_PAUSE: &str = "paused by the model";
/// How far a mistyped id may be from a real one and still be offered as "you meant this".
/// Ids carry a hash, so a slip is one or two characters; two goals of one workspace differ by
/// far more than this, and a wrong guess is worse than none.
const CANDIDATE_DISTANCE: usize = 6;
/// A one-line objective, not the whole quote: the tool answers "which goal is this", and the
/// user's verbatim objective can be a thousand characters.
const SUMMARY_LIMIT: usize = 160;
/// The list is read by a model with a context budget, so it is bounded and says so.
const LIST_LIMIT: usize = 20;

struct ModelGoals {
    store: Store,
    workspace_id: String,
    review_goal: Option<String>,
}

pub(crate) fn register(
    registry: &mut ToolRegistry,
    store: &Store,
    workspace_id: &str,
    review_goal: Option<&str>,
) {
    pet_tools::goal::register(
        registry,
        Arc::new(ModelGoals {
            store: store.clone(),
            workspace_id: workspace_id.into(),
            review_goal: review_goal.map(str::to_owned),
        }),
        review_goal,
    );
}

impl ModelGoals {
    fn verify_basis(&self, payload: &Value, basis: &str) -> Result<(), String> {
        super::provenance::verify(&self.store, payload, basis)
    }

    /// Every goal of this workspace, newest revision of each, in the store's own order.
    fn workspace_goals(&self) -> Result<Vec<GoalRecord>, String> {
        let rows =
            GoalService::new(self.store.clone()).list_for_workspace(&self.workspace_id, 200)?;
        Ok(rows
            .into_iter()
            .map(|(_, goal)| goal)
            .filter(|goal| goal.workspace_id == self.workspace_id)
            .collect())
    }

    /// The refusal a mistyped id deserves.
    ///
    /// `unknown goal` alone is a dead end: the model has no reader for the ids, so its only
    /// options are to retry the same wrong string or to give up — and giving up is what left a
    /// goal `active` forever in the real-work evaluation. The refusal therefore names the ids
    /// the caller probably meant, with the distance, and the two ways to act on them.
    fn unknown_goal(&self, requested: &str) -> String {
        let goals = match self.workspace_goals() {
            Ok(goals) => goals,
            // The read itself failed: naming that is honest, claiming an empty workspace
            // would send the model to create a goal it already has.
            Err(error) => {
                return format!(
                    "unknown goal \"{requested}\": this workspace's goals could not be read \
                     ({error}), so no candidate id can be offered. Call goal.list to see the \
                     error."
                );
            }
        };
        if goals.is_empty() {
            return format!(
                "unknown goal \"{requested}\": this workspace has no goals yet, so there is \
                 nothing to update. Call goal.create first if the work needs to carry across turns."
            );
        }
        let mut ranked: Vec<(usize, &str)> = goals
            .iter()
            .map(|goal| {
                (
                    edit_distance(requested, &goal.goal_id),
                    goal.goal_id.as_str(),
                )
            })
            .collect();
        ranked.sort_by(|left, right| left.0.cmp(&right.0).then(left.1.cmp(right.1)));
        let close: Vec<(usize, &str)> = ranked
            .into_iter()
            .take(2)
            .filter(|(distance, _)| *distance <= CANDIDATE_DISTANCE)
            .collect();
        if close.is_empty() {
            return format!(
                "unknown goal \"{requested}\": this workspace holds {} goal(s), and none of \
                 their ids is close to that one. Call goal.list to read the ids, then retry \
                 goal.update with one of them.",
                goals.len()
            );
        }
        let named = close
            .iter()
            .map(|(distance, goal_id)| {
                format!(
                    "\"{goal_id}\" ({distance} character{} away)",
                    if *distance == 1 { "" } else { "s" }
                )
            })
            .collect::<Vec<_>>()
            .join(" or ");
        format!(
            "unknown goal \"{requested}\": the closest id in this workspace is {named}. Retry \
             goal.update with that goalId, or call goal.list to read every goal in this workspace."
        )
    }
}

impl GoalControl for ModelGoals {
    fn basis_event(&self, ctx: &ToolContext, basis: &str) -> Result<String, String> {
        let identity = &ctx.identity;
        let turn_id = identity
            .turn_id
            .as_ref()
            .ok_or("basis requires a user turn")?;
        let store_error = |error: pet_store::StoreError| error.to_string();
        let no_opening = "basis requires the opening user message";
        let submission = self
            .store
            .turn(turn_id)
            .map_err(store_error)?
            .filter(|turn| {
                turn.session_id == identity.session_id && turn.branch_id == identity.branch_id
            })
            .and_then(|turn| turn.submission_id)
            .filter(|id| !id.starts_with("submission:goal-"))
            .ok_or(no_opening)?;
        let dedup = DedupKey::from_identity(identity, &submission);
        let admission = self.store.admission(&dedup).map_err(store_error)?;
        let event_id = admission
            .as_ref()
            .and_then(|receipt| receipt.admitted_event_id.as_deref())
            .ok_or(no_opening)?;
        let event = self
            .store
            .event_by_id(event_id)
            .map_err(store_error)?
            .filter(|event| {
                event.category == Category::UserIntent
                    && event.watermark.published_at.is_some()
                    && event.identity.turn_id.as_ref() == Some(turn_id)
                    && event.identity.session_id == identity.session_id
                    && event.identity.branch_id == identity.branch_id
                    && event.payload["intentKind"] == "user_message"
                    && event.payload["submissionId"].as_str() == Some(&submission)
            })
            .ok_or(no_opening)?;
        self.verify_basis(&event.payload, basis)?;
        Ok(event.event_id)
    }

    fn create(&self, ctx: &ToolContext, goal: NewGoal<'_>) -> Result<Value, String> {
        let service = GoalService::new(self.store.clone());
        service.validate_host_identity(&ctx.identity)?;
        let mut criteria = goal
            .criteria
            .iter()
            .map(|criterion| {
                serde_json::from_value::<Criterion>(criterion.clone())
                    .map_err(|error| format!("criteria: {error}"))
            })
            .collect::<Result<Vec<_>, _>>()?;
        if criteria.is_empty() {
            criteria.push(Criterion {
                id: "manual-confirmation".into(),
                statement: "No structured criteria were provided at creation; the user must confirm the result manually.".into(),
                required: true,
                kind: CriterionKind::Manual,
                evidence: json!({}),
                independence: Independence::UserAttested,
            });
        }
        if criteria
            .iter()
            .any(|criterion| criterion.kind == CriterionKind::Check)
            || !criteria.iter().any(|criterion| criterion.required)
        {
            return Err("criteria must include a required artifact, rubric or manual criterion; command checks are unavailable".into());
        }
        let acceptance = AcceptanceSpec {
            mode: AcceptanceMode::All,
            criteria,
            judge: super::acceptance::GoalJudge::default(),
        };
        let digest = pet_kernel::canonical::payload_digest(&json!([
            self.workspace_id,
            ctx.identity.session_id,
            ctx.identity.branch_id,
            ctx.identity.turn_id
        ]))
        .map_err(|error| error.to_string())?;
        let goal_id = format!("goal:model-{}", &digest[7..31]);
        // A retry of the same call in the same turn is the same goal: the id already
        // names (workspace, session, branch, turn). Answering a retry with a revision
        // conflict told the model its goal had vanished and invited yet another create.
        if let Some((revision, existing)) = service.read(&goal_id)? {
            // A retry after a crash may find the record saved and its blocks not yet written.
            super::runner::record_goal_blocks(&self.store, &ctx.identity, &existing, revision)?;
            return Ok(json!({"goalId": goal_id, "status": existing.status}));
        }
        // The goal is the sentence the caller declared as `objective` — the one the task and
        // the card read as the goal — when that sentence is one of the person's own sentences
        // verbatim. Storing `basis` in `objective` unconditionally (and the declared
        // objective in the subtitle) is what turned a verbatim requirement into a caption: a
        // caller that put the exact requirement in `objective` and a pointer in `basis`
        // continued, and was judged, on the pointer.
        //
        // A *paraphrased* objective is still the model's gloss, and the audited `basis` takes
        // that seat instead, so a goal can still never run toward a deliverable nobody asked
        // for. Either way both sentences are kept: the one not used as the objective becomes
        // the card's subtitle.
        let objective_is_verbatim = self
            .store
            .event_by_id(&goal.basis_event_id)
            .ok()
            .flatten()
            .is_some_and(|event| {
                super::provenance::quotes_verbatim(&self.store, &event.payload, goal.objective)
                    .unwrap_or(false)
            });
        let (objective, label) = if objective_is_verbatim {
            (
                goal.objective,
                (goal.basis != goal.objective).then_some(goal.basis),
            )
        } else {
            (
                goal.basis,
                (goal.objective != goal.basis).then_some(goal.objective),
            )
        };
        let mut record = GoalRecord::create(
            &goal_id,
            objective,
            &self.workspace_id,
            &format!("config:{}", self.workspace_id),
            acceptance,
            GoalBudget::default(),
            !goal.basis_event_id.is_empty(),
        )?;
        record.created_by = Some(GoalCreator::Model);
        record.basis = Some(goal.basis.to_string());
        record.basis_event_id = Some(goal.basis_event_id);
        record.objective_label = label.map(str::to_owned);
        service.save(record.clone(), None, &mutation(ctx)?)?;
        // The goal is in force from the turn that created it: its objective and acceptance
        // become live blocks on this branch now, so a compaction later in the same turn still
        // restates them verbatim, without waiting for a continuation turn to admit them.
        let revision = service
            .read(&goal_id)?
            .map(|(revision, _)| revision)
            .unwrap_or(record.revision);
        super::runner::record_goal_blocks(&self.store, &ctx.identity, &record, revision)?;
        Ok(json!({"goalId": goal_id, "status": "active"}))
    }

    fn update(&self, ctx: &ToolContext, change: GoalChange) -> Result<Value, String> {
        let service = GoalService::new(self.store.clone());
        service.validate_host_identity(&ctx.identity)?;
        let (revision, mut goal) = service
            .read(&change.goal_id)?
            .ok_or_else(|| self.unknown_goal(&change.goal_id))?;
        let bound = self.review_goal.as_deref() == Some(change.goal_id.as_str());
        if goal.workspace_id != self.workspace_id
            || (!bound && goal.created_by != Some(GoalCreator::Model))
        {
            return Err("goal.update requires the current continuation goal or a model-created goal in this workspace".into());
        }
        if matches!(goal.status, GoalStatus::Completed | GoalStatus::Cancelled) {
            return Err("a terminal goal cannot change status".into());
        }
        match change.status {
            GoalAction::SubmitReview => {
                if goal.status != GoalStatus::Active {
                    return Err("only an active goal can be submitted for review".into());
                }
                if !bound && goal.has_unsettled_attempts() {
                    return Err("an unsettled continuation owns this goal".into());
                }
                goal.model_update_note = change.evidence;
                let reply = json!({"goalId":goal.goal_id,"status":goal.status,
                    "reviewRequested":true,"criterionRevision":goal.revision});
                service.save(goal, Some(revision), &mutation(ctx)?)?;
                return Ok(reply);
            }
            GoalAction::Active => {
                if goal.status == GoalStatus::Paused && goal.next_action == MODEL_PAUSE {
                    // The model may put its own paused goal back to work, but that is not a
                    // person starting over: the stagnation window stays as it was.
                    goal.activate()?;
                    if goal.status == GoalStatus::Active {
                        goal.last_decision = GoalDecision::Continue;
                    }
                } else if goal.status != GoalStatus::Active {
                    return Err(
                        "a goal stopped by the user or runner requires the user to resume it"
                            .into(),
                    );
                }
            }
            GoalAction::Paused => {
                if goal.status != GoalStatus::Active {
                    return Err("only an active goal can be paused by the model".into());
                }
                goal.status = GoalStatus::Paused;
                goal.last_decision = GoalDecision::Pause;
                goal.next_action = MODEL_PAUSE.into();
            }
            GoalAction::Clear => {
                goal.status = GoalStatus::Cancelled;
                goal.last_decision = GoalDecision::Cancelled;
                // The reason goes on the goal itself: `nextAction` is what the card and the
                // page show, and a goal that stopped for a reason only the model's private
                // note carries is still the half-open state this action exists to end.
                goal.next_action = match change
                    .evidence
                    .as_deref()
                    .map(str::trim)
                    .filter(|reason| !reason.is_empty())
                {
                    Some(reason) => format!("closed by the model: {reason}"),
                    None => "closed by the model without a stated reason".into(),
                };
            }
        }
        goal.model_update_note = change.evidence;
        let reply = json!({"goalId": goal.goal_id, "status": goal.status});
        service.save(goal.clone(), Some(revision), &mutation(ctx)?)?;
        // A goal the model closed for good stops being re-stated on every request: the status
        // is durable first, then the blocks it makes false are withdrawn. Any other status
        // (active/paused/submit-review) leaves them exactly as they were.
        super::runner::retire_goal_blocks(&self.store, &ctx.identity, &goal)?;
        Ok(reply)
    }

    fn list(&self, _ctx: &ToolContext) -> Result<Value, String> {
        let mut goals = self.workspace_goals()?;
        // Active first: the tool exists so the model can find the goal it is still spending
        // turns on, and the store answers in id order.
        goals.sort_by(|left, right| {
            let rank = |goal: &GoalRecord| usize::from(goal.status != GoalStatus::Active);
            rank(left)
                .cmp(&rank(right))
                .then(left.goal_id.cmp(&right.goal_id))
        });
        let total = goals.len();
        let rows = goals
            .iter()
            .take(LIST_LIMIT)
            .map(|goal| {
                json!({
                    "goalId": goal.goal_id,
                    "status": goal.status,
                    // `objective` is the sentence the goal runs on and `objectiveLabel` the
                    // other sentence the model supplied, when it differs; which one is the
                    // goal is decided by the audit at creation, not by argument position.
                    "objective": quote_summary(&goal.objective),
                    "objectiveLabel": goal.objective_label,
                    "nextAction": quote_summary(&goal.next_action),
                    // Which goals `goal.update` will accept from the model: one it created, or
                    // the one this run is bound to. Naming it saves a refused call.
                    "modelCanUpdate": goal.created_by == Some(GoalCreator::Model)
                        || self.review_goal.as_deref() == Some(goal.goal_id.as_str()),
                })
            })
            .collect::<Vec<_>>();
        if total == 0 {
            Ok(json!({
                "goals": rows,
                "count": rows.len(),
                "total": total,
                "note": "No Goal-service goal records exist for this workspace. [live context] goal.objective at revision 0 and goal.steering.* blocks are derived user-message restatements, not Goal-service records, so they can appear while this list is empty; a recorded goal.objective at revision >= 1 reflects a Goal-service goal (from another workspace if shown beside this empty list). Closed goals stay listed here with their closed status after their live block retires. An empty result is not a reason to call goal.create; call goal.list to look up or check this workspace's Goal-service records.",
            }))
        } else {
            Ok(json!({
                "goals": rows,
                "count": rows.len(),
                "total": total,
            }))
        }
    }

    fn read(&self, _ctx: &ToolContext, goal_id: &str) -> Result<Value, String> {
        let service = GoalService::new(self.store.clone());
        let (_, goal) = service
            .read(goal_id)?
            .ok_or_else(|| self.unknown_goal(goal_id))?;
        if goal.workspace_id != self.workspace_id {
            return Err(format!(
                "goal \"{goal_id}\" belongs to another workspace: no goal of this workspace \
                 has that id. Call goal.list to read the ids here."
            ));
        }
        let criteria = goal
            .acceptance
            .criteria
            .iter()
            .map(|criterion| {
                json!({
                    "id": criterion.id,
                    "statement": quote_summary(&criterion.statement),
                    "required": criterion.required,
                    "kind": criterion.kind,
                    // Judged evidence at *this* revision, which is the fact the page's card
                    // labels "covered". The record's own `uncovered` list is only refreshed
                    // when a turn settles, so a goal that has not run yet would read as fully
                    // covered from it.
                    "covered": goal.evidence.iter().any(|item| {
                        item.criterion_id == criterion.id && item.goal_revision == goal.revision
                    }),
                })
            })
            .collect::<Vec<_>>();
        let terminal = matches!(goal.status, GoalStatus::Completed | GoalStatus::Cancelled);
        Ok(json!({
            "goalId": goal.goal_id,
            "status": goal.status,
            "decision": goal.last_decision,
            "nextAction": quote_summary(&goal.next_action),
            "objective": quote_summary(&goal.objective),
            "objectiveLabel": goal.objective_label,
            // A terminal goal takes no further status change, and saying so here saves the
            // refused call that a model would otherwise spend a turn discovering.
            "terminal": terminal,
            "criteria": criteria,
            "budget": goal.budget,
            "budgetSpent": goal.budget_spent,
            "consumedTurns": goal.consumed_turns.len(),
            "evidence": goal.evidence.len(),
            "modelCanUpdate": !terminal
                && (goal.created_by == Some(GoalCreator::Model)
                    || self.review_goal.as_deref() == Some(goal.goal_id.as_str())),
        }))
    }
}

/// One line of a longer text, cut on a character boundary and marked as cut.
fn quote_summary(text: &str) -> String {
    let mut chars = text.chars();
    let kept: String = chars.by_ref().take(SUMMARY_LIMIT).collect();
    if chars.next().is_some() {
        format!("{kept}…")
    } else {
        kept
    }
}

/// How many single-character edits turn `left` into `right`.
///
/// A model copies ids by hand, so "one character away" is the shape a mistake takes. The
/// distance is asked for two candidate ids over a bounded list, so the plain two-row
/// dynamic program is the right size for it.
fn edit_distance(left: &str, right: &str) -> usize {
    let left: Vec<char> = left.chars().collect();
    let right: Vec<char> = right.chars().collect();
    let mut previous: Vec<usize> = (0..=right.len()).collect();
    let mut current = vec![0usize; right.len() + 1];
    for (row, left_char) in left.iter().enumerate() {
        current[0] = row + 1;
        for (column, right_char) in right.iter().enumerate() {
            let substitute = previous[column] + usize::from(left_char != right_char);
            current[column + 1] = substitute
                .min(previous[column + 1] + 1)
                .min(current[column] + 1);
        }
        std::mem::swap(&mut previous, &mut current);
    }
    previous[right.len()]
}

fn mutation(ctx: &ToolContext) -> Result<String, String> {
    let operation = ctx
        .identity
        .operation_id
        .as_deref()
        .ok_or("missing goal tool operation id")?;
    let digest = pet_kernel::canonical::payload_digest(&json!([
        ctx.identity.session_id,
        ctx.identity.branch_id,
        ctx.identity.turn_id,
        operation
    ]))
    .map_err(|error| error.to_string())?;
    Ok(format!("goal-tool:{digest}"))
}
