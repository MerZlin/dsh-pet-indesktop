//! The `goal.*` RPC surface: what the 后台目标 page reads and what its one switch writes.
//!
//! The page is the only place a person can turn continuous work on (§16.4: 用户明确点
//! 「持续做至完成」才启用), so this port is deliberately narrow and every refusal is a
//! *result*, not a protocol error: "you did not perform the explicit action" and "this goal is
//! already finished" are answers a card has to render, and a client that sees an error learns
//! nothing except to retry.
//!
//! Two rules that live here rather than in the page, because they are facts and not presentation:
//!
//! * **The RPC requires the gesture.** `goal.create` is refused without `confirmedBy`
//!   naming that gesture. Model tools have a separate, audited entry point.
//! * **The scope is the host's.** `workspaceId` / `configRef` are filled from this process's
//!   configuration, so a client cannot point a goal at somebody else's workspace.

use pet_rpc::{GoalPort, RpcCode, RpcFault};
use serde_json::{json, Value};

use super::attestation::AttestationBasis;
use super::{
    AcceptanceSpec, CriterionKind, GoalBudget, GoalDecision, GoalRecord, GoalService, GoalStatus,
};

/// The one gesture that authorises continuous work.
pub const AUTHORISING_GESTURE: &str = "user_clicked_continue_until_done";

pub struct HarnessGoalPort {
    service: GoalService,
    workspace_id: String,
    config_ref: String,
    harness: Option<crate::Harness>,
}

impl HarnessGoalPort {
    pub fn new(
        store: pet_store::Store,
        workspace_id: impl Into<String>,
        config_ref: impl Into<String>,
    ) -> Self {
        Self {
            service: GoalService::new(store),
            workspace_id: workspace_id.into(),
            config_ref: config_ref.into(),
            harness: None,
        }
    }

    pub fn with_harness(mut self, harness: crate::Harness) -> Self {
        // The port is the production entry that attests: the service has to know which tree
        // the reviewed files live in before it can confirm a verdict against them.
        self.service = self
            .service
            .with_workspace_root(harness.config().workspace.clone());
        self.harness = Some(harness);
        self
    }

    fn refused(kind: &str, reason: &str) -> Value {
        json!({"kind": kind, "accepted": false, "reason": reason})
    }

    /// A refusal that names itself twice: `reason` is the stable code a client switches on,
    /// and `detail` is the sentence — so a client that has no translation for this code
    /// still reads which fact to fix instead of "the rubric was refused".
    fn refused_detail(kind: &str, refusal: &super::RubricTextRefusal) -> Value {
        json!({
            "kind": kind,
            "accepted": false,
            "reason": refusal.code(),
            "detail": refusal.detail(),
        })
    }

    /// The identity the caller says it is, when it says anything.
    ///
    /// Optional on purpose: only a criterion that offers rubric **text** needs one, and a
    /// client that pins an existing reference predates this field. When it is present its
    /// shape is checked here (namespaced ids, an epoch) and its *host* is checked by the
    /// service, which is the only place that knows what this store belongs to.
    fn identity(params: &Value) -> Result<Option<pet_kernel::Identity>, RpcFault> {
        let Some(value) = params.get("identity") else {
            return Ok(None);
        };
        let identity: pet_kernel::Identity = serde_json::from_value(value.clone())
            .map_err(|_| RpcFault::new(RpcCode::InvalidParams, "identity does not parse"))?;
        identity
            .validate()
            .map_err(|error| RpcFault::new(RpcCode::InvalidParams, error))?;
        Ok(Some(identity))
    }

    /// The session whose branch this scheduler window runs on.
    ///
    /// The assembler reads the goal block from the turn's own session/branch, so a delivery
    /// run under the old `session:goal-window-*` identity wrote a block nobody read. A
    /// caller that names the session it serves answers first; otherwise the goal's own
    /// provenance does — the admitted user turn that authorised a model-created goal, or the
    /// turn of an earlier continuation. The namespaced identity stays as the last resort for
    /// a goal that has neither, which is a page-created goal before its first turn.
    fn window_identity(
        params: &Value,
        harness: &crate::Harness,
        goal: &GoalRecord,
    ) -> Result<pet_kernel::Identity, RpcFault> {
        let host = |session_id: &str, branch_id: &str| {
            pet_kernel::Identity::new(
                &harness.config().profile_id,
                &harness.config().instance_id,
                harness.config().instance_epoch,
                &harness.config().backend_id,
                session_id,
                branch_id,
            )
        };
        if let Some(identity) = Self::identity(params)? {
            return Ok(host(&identity.session_id, &identity.branch_id));
        }
        if let Some(event) = goal
            .basis_event_id
            .as_deref()
            .and_then(|id| harness.store().event_by_id(id).ok().flatten())
        {
            return Ok(host(&event.identity.session_id, &event.identity.branch_id));
        }
        if let Some(turn) = goal
            .last_turn_id
            .as_deref()
            .and_then(|id| harness.store().turn(id).ok().flatten())
        {
            return Ok(host(&turn.session_id, &turn.branch_id));
        }
        let suffix = crate::suffix(&goal.goal_id);
        Ok(host(
            &format!("session:goal-window-{suffix}"),
            &format!("branch:goal-window-{suffix}"),
        ))
    }

    /// The backend this process was assembled for, when it was assembled with a harness.
    fn host_backend(&self) -> Option<String> {
        self.harness
            .as_ref()
            .map(|harness| harness.config().backend_id.clone())
    }

    /// Evidence supplies the judged attempt and digest. An unrun model goal instead offers
    /// the audited basis turn and current workspace for manual review only; edited criteria
    /// never borrow an attempt from the previous revision.
    fn uncovered_facts(goal: &GoalRecord, basis: Option<&AttestationBasis>) -> Vec<Value> {
        goal.acceptance
            .criteria
            .iter()
            .filter_map(|criterion| {
                let judged = goal.evidence.iter().find(|item| {
                    item.criterion_id == criterion.id && item.goal_revision == goal.revision
                });
                if criterion.kind == CriterionKind::Manual && judged.is_none() {
                    if let Some(basis) = basis {
                        return Some(json!({
                            "criterionId": criterion.id,
                            "attempt": AttestationBasis::ATTEMPT,
                            "turnId": basis.turn_id,
                            "workspaceDigest": basis.workspace_digest,
                        }));
                    }
                }
                goal.uncovered.contains(&criterion.id).then(|| {
                    json!({
                        "criterionId": criterion.id,
                        "attempt": judged.map(|item| item.attempt),
                        "turnId": judged.and(goal.last_turn_id.as_deref()),
                        "workspaceDigest": judged.map(|item| item.workspace_digest.as_str()),
                    })
                })
            })
            .collect()
    }

    /// The digest this revision's evidence was judged against.
    ///
    /// It is the value [`super::service::workspace_digest`] produced when the turn started and
    /// the evidence stored, read back rather than recomputed: a card must not walk the whole
    /// workspace (once per goal, on every list) to report a fact the record already holds.
    fn judged_digest(goal: &GoalRecord) -> Option<&str> {
        goal.evidence
            .iter()
            .find(|item| item.goal_revision == goal.revision)
            .map(|item| item.workspace_digest.as_str())
    }

    /// The acceptance as the page reads it: the spec, with the facts above folded into the rows
    /// of the criteria that are still unmet.
    ///
    /// The page draws one row per criterion and looks for the attempt on that row; a separate
    /// list alone would leave 「我已核对」 greyed out.
    fn acceptance_with_facts(goal: &GoalRecord, facts: &[Value]) -> Value {
        let mut acceptance = json!(goal.acceptance);
        let Some(rows) = acceptance.get_mut("criteria").and_then(Value::as_array_mut) else {
            return acceptance;
        };
        for row in rows.iter_mut() {
            let id = row["id"].clone();
            let Some(fact) = facts.iter().find(|fact| fact["criterionId"] == id) else {
                continue;
            };
            let (Some(row), Some(fact)) = (row.as_object_mut(), fact.as_object()) else {
                continue;
            };
            for (key, value) in fact {
                if key != "criterionId" {
                    row.insert(key.clone(), value.clone());
                }
            }
        }
        acceptance
    }

    fn initial_attestation_basis(
        &self,
        goal: &GoalRecord,
    ) -> Result<Option<AttestationBasis>, String> {
        match &self.harness {
            Some(harness) => self
                .service
                .initial_attestation_basis(goal, &harness.config().workspace),
            None => Ok(None),
        }
    }

    /// The card's `budget` object.
    ///
    /// The IPC contract has always required three integers there, so "no ceiling" is
    /// spoken as the largest value a card can carry rather than by dropping the keys: an
    /// older client keeps parsing the same shape, and a comparison `spent >= max` is never
    /// true. A client that wants to display "unlimited" maps this sentinel itself.
    fn card_budget(budget: &GoalBudget) -> Value {
        const UNBOUNDED: u64 = u64::MAX;
        json!({
            "maxContinuations": budget.max_continuations.unwrap_or(UNBOUNDED),
            "maxWorkRequests": budget.max_work_requests.unwrap_or(UNBOUNDED),
            "maxActiveMs": budget.max_active_ms.unwrap_or(UNBOUNDED),
        })
    }

    /// The record's next action plus the one fact the record cannot state about its own judge.
    ///
    /// An acceptance that names the evaluator but has no artifact or rubric has nothing to send
    /// it; the card says that where a reader already looks for "what happens next", instead of
    /// showing a selector that never runs.
    fn next_action_text(goal: &GoalRecord) -> String {
        match goal.acceptance.evaluator_note() {
            Some(note) => format!("{}; {note}", goal.next_action),
            None => goal.next_action.clone(),
        }
    }

    fn card(&self, revision: u64, goal: &GoalRecord) -> Value {
        let basis = self.initial_attestation_basis(goal).ok().flatten();
        let facts = Self::uncovered_facts(goal, basis.as_ref());
        json!({
            "kind": "goal.card",
            "goalId": goal.goal_id,
            "revision": goal.revision,
            "storedRevision": revision,
            "workspaceDigest": Self::judged_digest(goal),
            "objective": goal.objective,
            // The other sentence the model supplied, when it differs from the goal above: the
            // card shows it as a subtitle, never as the thing the goal runs on. Not declared
            // in `goalCardBody` yet — that is a frozen-contract revision (docs/BACKLOG.md).
            "objectiveLabel": goal.objective_label,
            "status": goal.status,
            "decision": goal.last_decision,
            "nextAction": Self::next_action_text(goal),
            "budget": Self::card_budget(&goal.budget),
            "budgetSpent": goal.budget_spent,
            "uncovered": goal.uncovered,
            "uncoveredFacts": facts,
            "completionProposals": goal.completion_proposals,
            "consumedTurns": goal.consumed_turns.len(),
            "deliveredWindows": goal.delivered_windows,
            "acceptance": Self::acceptance_with_facts(goal, &facts),
            "evidence": goal.evidence.iter().map(|proof| json!({
                "criterionId": proof.criterion_id,
                "passed": proof.passed,
                "evidenceRef": proof.evidence_ref,
                "goalRevision": proof.goal_revision,
                "attempt": proof.attempt,
                "independence": proof.independence,
            })).collect::<Vec<_>>(),
        })
    }

    fn fault(error: String) -> RpcFault {
        RpcFault::new(RpcCode::InternalError, error)
    }

    fn mutation(params: &Value) -> Result<String, RpcFault> {
        params
            .get("mutationId")
            .and_then(Value::as_str)
            .filter(|value| !value.trim().is_empty())
            .map(str::to_string)
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "mutationId is required"))
    }

    fn goal_id(params: &Value) -> Result<String, RpcFault> {
        params
            .get("goalId")
            .and_then(Value::as_str)
            .filter(|value| !value.trim().is_empty())
            .map(str::to_string)
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "goalId is required"))
    }

    fn this_workspace(&self, goal: &GoalRecord) -> Result<(), RpcFault> {
        if goal.workspace_id != self.workspace_id {
            return Err(Self::fault(
                "this goal belongs to another workspace".to_string(),
            ));
        }
        Ok(())
    }
}

impl GoalPort for HarnessGoalPort {
    fn attest_manual(&self, params: &Value) -> Result<Value, RpcFault> {
        let invalid = |reason: &str| RpcFault::new(RpcCode::InvalidParams, reason);
        let identity: pet_kernel::Identity = serde_json::from_value(params["identity"].clone())
            .map_err(|_| invalid("full identity is required"))?;
        identity.validate().map_err(|error| invalid(&error))?;
        let goal_id = Self::goal_id(params)?;
        let (version, goal) = self
            .service
            .read(&goal_id)
            .map_err(Self::fault)?
            .ok_or_else(|| invalid("unknown goal"))?;
        self.this_workspace(&goal)?;
        let text = params["confirmationText"]
            .as_str()
            .filter(|value| !value.trim().is_empty() && value.len() <= 16000)
            .ok_or_else(|| invalid("confirmationText must be nonempty and at most 16000 bytes"))?;
        let expected = params["expectedRevision"]
            .as_u64()
            .ok_or_else(|| invalid("expectedRevision is required"))?;
        let attempt = params["attempt"]
            .as_u64()
            .filter(|value| *value > 0)
            .ok_or_else(|| invalid("positive attempt is required"))?;
        let digest = params["workspaceDigest"]
            .as_str()
            .filter(|value| pet_kernel::canonical::is_digest(value))
            .ok_or_else(|| invalid("workspaceDigest is required"))?;
        let criterion = params["criterionId"]
            .as_str()
            .ok_or_else(|| invalid("criterionId is required"))?;
        self.service
            .validate_attestation_identity(&identity)
            .map_err(|error| invalid(&error))?;
        if let Some(harness) = &self.harness {
            if identity.backend_id != harness.config().backend_id {
                return Err(invalid("manual attestation backend mismatch"));
            }
        }
        if version != expected {
            return Ok(Self::refused("goal.attestManual", "revision_conflict"));
        }
        if let Some(basis) = self.initial_attestation_basis(&goal).map_err(Self::fault)? {
            if attempt != AttestationBasis::ATTEMPT
                || identity.turn_id.as_deref() != Some(basis.turn_id.as_str())
                || digest != basis.workspace_digest
            {
                return Err(invalid(
                    "manual attestation basis changed; reload before retrying",
                ));
            }
        }
        if goal.status == GoalStatus::WaitingReview {
            let harness = self
                .harness
                .as_ref()
                .ok_or_else(|| invalid("review host is unavailable"))?;
            if identity.turn_id != goal.last_turn_id
                || self
                    .service
                    .workspace_state(&harness.config().workspace)
                    .map_err(Self::fault)?
                    .digest
                    != digest
            {
                return Err(invalid(
                    "review turn or workspace changed; reload before confirming",
                ));
            }
            let terminal = self
                .service
                .store
                .read_turn_terminal(
                    &identity.session_id,
                    &identity.branch_id,
                    identity.turn_id.as_deref(),
                )
                .map_err(|error| Self::fault(error.to_string()))?;
            if !terminal.is_some_and(|event| event.identity == identity) {
                return Err(invalid(
                    "manual attestation does not name the reviewed turn",
                ));
            }
        }
        let mutation = Self::mutation(params)?;
        let updated = self
            .service
            .attest_manual_record(
                &goal_id,
                expected,
                criterion,
                digest,
                attempt,
                (
                    &mutation,
                    json!({"identity":identity.to_value(),"confirmationText":text}),
                ),
            )
            .map_err(|error| invalid(&error))?;
        // The attestation is the one path a person closes a goal with, and it can complete it:
        // the record is saved by now, so the blocks that said the work was still running are
        // withdrawn on the branch this attestation names.
        super::runner::retire_goal_blocks(&self.service.store, &identity, &updated)
            .map_err(Self::fault)?;
        let mut card = self.card(version + 1, &updated);
        card["kind"] = json!("goal.attestManual");
        card["accepted"] = json!(true);
        Ok(card)
    }

    fn submit_window<'a>(
        &'a self,
        params: &'a Value,
    ) -> pet_kernel::ports::BoxFut<'a, Result<Value, RpcFault>> {
        Box::pin(async move {
            let harness = self
                .harness
                .as_ref()
                .ok_or_else(|| Self::fault("goal window submit not assembled".into()))?
                .clone();
            let goal_id = Self::goal_id(params)?;
            let window = params["windowKey"]
                .as_str()
                .filter(|key| {
                    !key.is_empty()
                        && key.len() <= 128
                        && key
                            .chars()
                            .all(|c| c.is_ascii_alphanumeric() || "-_.".contains(c))
                })
                .ok_or_else(|| {
                    RpcFault::new(
                        RpcCode::InvalidParams,
                        "windowKey must be stable alphanumeric/-_./ token",
                    )
                })?
                .to_string();
            let (_, goal) = self
                .service
                .read(&goal_id)
                .map_err(Self::fault)?
                .ok_or_else(|| Self::fault("unknown goal".into()))?;
            self.this_workspace(&goal)?;
            if goal.delivered_windows.contains(&window) {
                // R6: a result's `kind` is paired with the method that was answered, so a
                // client can dispatch on it. This success used to carry **no** `kind` at all
                // — valid JSON that no result union could accept, i.e. a frame a strict
                // client could not read as a reply.
                return Ok(json!({
                    "kind":"goal.submitWindow",
                    "accepted":true,
                    "delivery":"already_accepted",
                    "replayed":true,
                }));
            }
            if goal.status != GoalStatus::Active {
                return Ok(Self::refused("goal.submitWindow", "goal_not_active"));
            }
            let identity = Self::window_identity(params, &harness, &goal)?;
            match harness.admit_goal_window(goal_id, window, identity).await {
                Ok(status) => Ok(json!({
                    "kind":"goal.submitWindow",
                    "accepted":true,
                    "delivery":"accepted",
                    "status":status,
                })),
                Err(reason) => Ok(Self::refused("goal.submitWindow", &reason)),
            }
        })
    }

    fn list(&self, _params: &Value) -> Result<Value, RpcFault> {
        // Filter by workspace **before** the page: a global `LIMIT 200` can hide this
        // workspace's goal behind goals that belong elsewhere.
        let rows = self
            .service
            .list_for_workspace(&self.workspace_id, 200)
            .map_err(|error| Self::fault(format!("goal list failed: {error}")))?;
        let mut goals = Vec::new();
        for (revision, goal) in rows {
            if goal.workspace_id != self.workspace_id {
                continue;
            }
            goals.push(self.card(revision, &goal));
        }
        Ok(json!({
            "kind": "goal.list",
            "workspaceId": self.workspace_id,
            // What the page has to say when it cannot offer the switch at all: continuous work is
            // opt-in, so "off" is the ordinary state and not an error.
            "continuousWork": !goals.is_empty(),
            "goals": goals,
        }))
    }

    fn read(&self, params: &Value) -> Result<Value, RpcFault> {
        let goal_id = Self::goal_id(params)?;
        let (revision, goal) = self
            .service
            .read(&goal_id)
            .map_err(Self::fault)?
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "unknown goal"))?;
        self.this_workspace(&goal)?;
        let mut card = self.card(revision, &goal);
        card["kind"] = json!("goal.read");
        Ok(card)
    }

    fn create(&self, params: &Value) -> Result<Value, RpcFault> {
        // The gesture, not a boolean the page could default to true.
        let confirmed = params
            .get("confirmedBy")
            .and_then(Value::as_str)
            .is_some_and(|value| value == AUTHORISING_GESTURE);
        if !confirmed {
            return Ok(Self::refused(
                "goal.create",
                "explicit_user_action_required",
            ));
        }
        let objective = params
            .get("objective")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "objective is required"))?;
        let mut acceptance: AcceptanceSpec = serde_json::from_value(
            params
                .get("acceptance")
                .cloned()
                .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "acceptance is required"))?,
        )
        .map_err(|error| {
            RpcFault::new(
                RpcCode::InvalidParams,
                format!("acceptance does not parse: {error}"),
            )
        })?;
        if acceptance.criteria.is_empty() {
            // §16.4 ⑥: no criteria means "no way to be done", which is not something a person
            // should be able to switch on by accident.
            return Ok(Self::refused("goal.create", "acceptance_has_no_criteria"));
        }
        if !acceptance.has_required() {
            // Same rule, one step in: a criterion nobody marked `required` cannot complete
            // anything. Refused at the write surface so the goal is never created into a state
            // whose only possible answers are "keep buying turns" or "inconclusive".
            return Ok(Self::refused(
                "goal.create",
                "acceptance_has_no_required_criterion",
            ));
        }
        // A rubric a person writes lands in the store, so a criterion that offers text has
        // to name who is asking before anything is validated or written. Criteria that pin
        // an existing `rubricRef` need no identity, so a client from before this path keeps
        // working unchanged.
        let identity = Self::identity(params)?;
        let host_backend = self.host_backend();
        let rubric_puts = match self.service.materialize_rubric_texts(
            &mut acceptance,
            identity.as_ref(),
            host_backend.as_deref(),
        ) {
            Ok(puts) => puts,
            Err(refusal) => return Ok(Self::refused_detail("goal.create", &refusal)),
        };
        acceptance.validate().map_err(|error| {
            RpcFault::new(RpcCode::InvalidParams, format!("acceptance: {error}"))
        })?;
        // No `budget` means no ceiling: the goal continues while its turns make progress.
        // Only a number the person sent becomes a limit.
        let mut budget = GoalBudget::default();
        if let Some(requested) = params.get("budget") {
            let requested = requested.as_object().ok_or_else(|| {
                RpcFault::new(RpcCode::InvalidParams, "budget must be an object or null")
            })?;
            let read = |name: &str| -> Result<Option<u64>, RpcFault> {
                match requested.get(name) {
                    None | Some(Value::Null) => Ok(None),
                    Some(value) => value.as_u64().map(Some).ok_or_else(|| {
                        RpcFault::new(
                            RpcCode::InvalidParams,
                            format!("budget.{name} must be a non-negative integer or null"),
                        )
                    }),
                }
            };
            budget.max_continuations = read("maxContinuations")?;
            budget.max_work_requests = read("maxWorkRequests")?;
            budget.max_active_ms = read("maxActiveMs")?;
            budget.max_turns = read("maxTurns")?;
            budget.stagnation_repeats = read("stagnationRepeats")?;
            budget
                .validate()
                .map_err(|error| RpcFault::new(RpcCode::InvalidParams, error))?;
        }
        let goal_id = params
            .get("goalId")
            .and_then(Value::as_str)
            .map(str::to_string)
            .unwrap_or_else(|| {
                format!(
                    "goal:{}",
                    &pet_kernel::canonical::sha256_digest(
                        format!("{objective}\u{1f}{}", self.workspace_id).as_bytes()
                    )[7..23]
                )
            });
        if self.service.read(&goal_id).map_err(Self::fault)?.is_some() {
            return Ok(Self::refused("goal.create", "goal_id_already_exists"));
        }
        let record = GoalRecord::create(
            &goal_id,
            objective,
            &self.workspace_id,
            &self.config_ref,
            acceptance,
            budget,
            // The explicit gesture is what makes this create legal; nothing else reaches here.
            confirmed,
        )
        .map_err(|error| RpcFault::new(RpcCode::InvalidParams, error))?;
        self.service
            .save(record.clone(), None, &Self::mutation(params)?)
            .map_err(Self::fault)?;
        // The saved goal record pins these rubrics by digest, so their claims end here.
        for put in rubric_puts {
            put.adopt();
        }
        let mut card = self.card(1, &record);
        card["kind"] = json!("goal.create");
        card["accepted"] = json!(true);
        Ok(card)
    }

    fn update(&self, params: &Value) -> Result<Value, RpcFault> {
        let goal_id = Self::goal_id(params)?;
        let (revision, goal) = self
            .service
            .read(&goal_id)
            .map_err(Self::fault)?
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "unknown goal"))?;
        self.this_workspace(&goal)?;
        let expected = params
            .get("expectedRevision")
            .and_then(Value::as_u64)
            .unwrap_or(revision);
        if expected != revision {
            return Ok(json!({
                "kind": "goal.update",
                "accepted": false,
                "reason": "revision_conflict",
                "storedRevision": revision,
            }));
        }
        let acceptance_value = params
            .get("acceptance")
            .cloned()
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "acceptance is required"))?;
        // A client from before the judge selector sends `mode` and `criteria` only. Its
        // silence is not a request to switch back to the in-harness judge: the stored judge is
        // inherited, and only an explicit non-null `judge` changes it.
        let mut acceptance_value = acceptance_value;
        let judge_stated = acceptance_value
            .get("judge")
            .is_some_and(|value| !value.is_null());
        if !judge_stated {
            if let Some(object) = acceptance_value.as_object_mut() {
                object.remove("judge");
            }
        }
        let mut acceptance: AcceptanceSpec =
            serde_json::from_value(acceptance_value).map_err(|error| {
                RpcFault::new(
                    RpcCode::InvalidParams,
                    format!("acceptance does not parse: {error}"),
                )
            })?;
        if !judge_stated {
            acceptance.judge = goal.acceptance.judge;
        }
        if !acceptance.has_required() {
            return Ok(Self::refused(
                "goal.update",
                "acceptance_has_no_required_criterion",
            ));
        }
        // Editing acceptance takes the same write path as creating it: a changed rubric is
        // also bytes this host has to land, and leaving update on the reference-only shape
        // would make the rubric tier editable only by deleting the goal.
        let identity = Self::identity(params)?;
        let host_backend = self.host_backend();
        let rubric_puts = match self.service.materialize_rubric_texts(
            &mut acceptance,
            identity.as_ref(),
            host_backend.as_deref(),
        ) {
            Ok(puts) => puts,
            Err(refusal) => return Ok(Self::refused_detail("goal.update", &refusal)),
        };
        let updated = self
            .service
            .update_acceptance(&goal_id, revision, acceptance, &Self::mutation(params)?)
            .map_err(|error| RpcFault::new(RpcCode::InvalidParams, error))?;
        // The updated goal record pins these rubrics by digest, so their claims end here.
        for put in rubric_puts {
            put.adopt();
        }
        let mut card = self.card(updated.revision, &updated);
        card["kind"] = json!("goal.update");
        card["accepted"] = json!(true);
        Ok(card)
    }

    fn pause(&self, params: &Value) -> Result<Value, RpcFault> {
        self.set_status(params, "goal.pause", |goal| {
            if matches!(goal.status, GoalStatus::Completed | GoalStatus::Cancelled) {
                return Err("a finished goal cannot be paused".to_string());
            }
            goal.status = GoalStatus::Paused;
            goal.last_decision = GoalDecision::Pause;
            goal.next_action = "paused by the user; resume when you want it to continue".into();
            Ok(())
        })
    }

    /// Resumes a goal, optionally raising a ceiling in the same act.
    ///
    /// `budget` carries absolute values and `budgetAdd` carries increments; either may be
    /// omitted. This is the entry point an exhausted goal needs: the record, its evidence,
    /// its acceptance and its consumed turns survive, and nothing has to be recreated to
    /// continue. A lower ceiling is allowed to be stated, but it resumes nothing — the
    /// goal stays paused and says which budget is consumed.
    fn resume(&self, params: &Value) -> Result<Value, RpcFault> {
        let goal_id = Self::goal_id(params)?;
        let (revision, mut goal) = self
            .service
            .read(&goal_id)
            .map_err(Self::fault)?
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "unknown goal"))?;
        self.this_workspace(&goal)?;
        if let Some(expected) = params.get("expectedRevision").and_then(Value::as_u64) {
            if expected != revision {
                return Ok(json!({
                    "kind": "goal.resume",
                    "accepted": false,
                    "reason": "revision_conflict",
                    "storedRevision": revision,
                }));
            }
        }
        let empty = serde_json::Map::new();
        let absolute = match params.get("budget") {
            None | Some(Value::Null) => &empty,
            Some(Value::Object(map)) => map,
            Some(_) => {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "budget must be an object or null",
                ));
            }
        };
        let additions = match params.get("budgetAdd") {
            None | Some(Value::Null) => &empty,
            Some(Value::Object(map)) => map,
            Some(_) => {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "budgetAdd must be an object or null",
                ));
            }
        };
        for (map, allowed) in [
            (
                absolute,
                &[
                    "maxContinuations",
                    "maxWorkRequests",
                    "maxActiveMs",
                    "maxTurns",
                    "stagnationRepeats",
                ][..],
            ),
            (
                additions,
                &[
                    "addContinuations",
                    "addWorkRequests",
                    "addActiveMs",
                    "addTurns",
                ][..],
            ),
        ] {
            if let Some(unknown) = map.keys().find(|key| !allowed.contains(&key.as_str())) {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    format!("unknown budget field {unknown}"),
                ));
            }
        }
        goal.raise_budget(absolute, additions)
            .map_err(|error| RpcFault::new(RpcCode::InvalidParams, error))?;
        if let Err(reason) = goal.resume() {
            return Ok(Self::refused("goal.resume", &reason));
        }
        if goal.status == GoalStatus::Active {
            goal.last_decision = GoalDecision::Continue;
        }
        self.service
            .save(goal.clone(), Some(revision), &Self::mutation(params)?)
            .map_err(Self::fault)?;
        let mut card = self.card(revision + 1, &goal);
        card["kind"] = json!("goal.resume");
        card["accepted"] = json!(true);
        Ok(card)
    }
}

impl HarnessGoalPort {
    fn set_status<F>(&self, params: &Value, kind: &str, change: F) -> Result<Value, RpcFault>
    where
        F: FnOnce(&mut GoalRecord) -> Result<(), String>,
    {
        let goal_id = Self::goal_id(params)?;
        let (revision, mut goal) = self
            .service
            .read(&goal_id)
            .map_err(Self::fault)?
            .ok_or_else(|| RpcFault::new(RpcCode::InvalidParams, "unknown goal"))?;
        self.this_workspace(&goal)?;
        if let Some(expected) = params.get("expectedRevision").and_then(Value::as_u64) {
            if expected != revision {
                return Ok(json!({
                    "kind": kind,
                    "accepted": false,
                    "reason": "revision_conflict",
                    "storedRevision": revision,
                }));
            }
        }
        if let Err(reason) = change(&mut goal) {
            return Ok(Self::refused(kind, &reason));
        }
        self.service
            .save(goal.clone(), Some(revision), &Self::mutation(params)?)
            .map_err(Self::fault)?;
        let mut card = self.card(revision + 1, &goal);
        card["kind"] = json!(kind);
        card["accepted"] = json!(true);
        Ok(card)
    }
}
