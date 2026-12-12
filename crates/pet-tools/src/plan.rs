//! The `plan.update` tool and the one shape a plan is written in.
//!
//! Three consumers need the same answer to "what is the plan": the turn that is running, the
//! projection a panel draws, and the assembly that has to carry unfinished work across a
//! compaction or a restart into a new process. Two of those used to read a host-side ledger
//! file while the third had nothing, so a Harness turn could not update the plan at all and the
//! old ledger could still be injected beside it (B13).
//!
//! A plan here is **one fact with one home**: the bytes of the last `plan.update` result in the
//! branch's durable log. The tool writes no file, holds no state between calls, and answers with
//! the whole canonical snapshot, so:
//!
//! * the projection reads the same bytes the model wrote (`Plan::parse`),
//! * compaction carries the snapshot as an ordinary tool result — the records it summarizes are
//!   the records this parse sees, and
//! * recovery after a restart reads the log it already has to read, through
//!   [`latest`](Plan::latest), so there is no second source to reconcile.
//!
//! **A completed item is a model claim.** `plan.update` reports what the model says it did; it
//! is not evidence that the work happened, and nothing here may be read as acceptance. The
//! harness settles a turn on `VerificationEvidence`, and `completed` is only ever reachable with
//! `completed_verified` (`pet-kernel`'s `event.rs`), so a plan whose items are all `completed`
//! is still a plan: see [`PlanCompletion::basis`], which never says anything else.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use pet_kernel::event::{EffectClass, ErrorClass, RiskLevel, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool,
    ToolContext, ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::CancelToken;

use crate::{build_prepared, operation_id};

pub const PLAN_TOOL: &str = "plan.update";
pub const PLAN_VERSION: &str = "1";

/// Items one plan may hold. A longer list is not a plan, it is a transcript.
pub const PLAN_MAX_ITEMS: usize = 50;

/// Characters of one item's text.
pub const PLAN_ITEM_MAX_CHARS: usize = 400;

/// Characters of one item's id.
pub const PLAN_ID_MAX_CHARS: usize = 64;

/// What one answer may produce — the descriptor's promise, kept by the renderer.
pub const PLAN_ANSWER_BYTES: u64 =
    pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64;

/// The basis of every completion claim this tool makes. There is exactly one, and it is never
/// "verified": evidence comes from the verifier, not from the model's own list.
pub const PLAN_COMPLETION_BASIS: &str = "model_claim";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PlanStatus {
    Pending,
    InProgress,
    Completed,
}

impl PlanStatus {
    fn parse(text: &str) -> Option<PlanStatus> {
        match text {
            "pending" => Some(PlanStatus::Pending),
            "in_progress" => Some(PlanStatus::InProgress),
            "completed" => Some(PlanStatus::Completed),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            PlanStatus::Pending => "pending",
            PlanStatus::InProgress => "in_progress",
            PlanStatus::Completed => "completed",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PlanItem {
    pub id: String,
    pub text: String,
    pub status: PlanStatus,
}

/// The bounds `plan.update` enforced, declared in the snapshot it answers with.
///
/// A reader must not restate these numbers. The desktop app stores the snapshot and later
/// decides whether a stored copy still fits, and a second copy of "50 items / 400 chars" in
/// another language drifts the moment this file changes — the app would then refuse plans this
/// engine accepts, or accept ones it would have refused. The declaration travels in the same
/// bytes as the plan, so the read-back path (a projection, a compaction, a recovery pass) has it
/// too. A snapshot written before this declaration existed carries none, and a reader must treat
/// that as "not declared", never as "the current numbers must be it".
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PlanLimits {
    pub max_items: usize,
    pub max_item_chars: usize,
    pub max_id_chars: usize,
}

impl PlanLimits {
    /// The bounds this build enforces — the one place the numbers are spoken.
    pub const CURRENT: PlanLimits = PlanLimits {
        max_items: PLAN_MAX_ITEMS,
        max_item_chars: PLAN_ITEM_MAX_CHARS,
        max_id_chars: PLAN_ID_MAX_CHARS,
    };
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PlanCounts {
    pub total: usize,
    pub pending: usize,
    pub in_progress: usize,
    pub completed: usize,
}

/// What the plan says about being finished.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PlanCompletion {
    /// The plan has no items at all, which is a fact about the plan, not about the task.
    Empty,
    /// Items are still open.
    Remaining { open: usize },
    /// Every item is marked completed *by the model*.
    AllCompletedByModel,
}

impl PlanCompletion {
    /// How a completion claim is grounded. Always [`PLAN_COMPLETION_BASIS`]: a list the model
    /// wrote about its own work cannot be the evidence that the work is right.
    pub fn basis(self) -> &'static str {
        PLAN_COMPLETION_BASIS
    }
}

/// What a plan snapshot could not be read as.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PlanError(pub String);

impl std::fmt::Display for PlanError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(&self.0)
    }
}

/// The canonical plan of one branch.
///
/// `limits` is the declaration described on [`PlanLimits`]: `Some` when the snapshot that
/// produced this plan carried one (every answer this build writes does), `None` for a snapshot
/// written before the declaration existed. The fold keeps it, so `to_value` round-trips what it
/// read instead of inventing bounds the record never stated.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PlanRevision {
    pub plan_id: String,
    pub revision: u64,
    pub base_revision: u64,
    pub snapshot_digest: String,
    pub changed: bool,
    pub removed_ids: Vec<String>,
    pub replaced_ids: Vec<String>,
    pub created_by_turn: Option<String>,
}

impl PlanRevision {
    pub fn between(plan_id: impl Into<String>, base: &Plan, next: &Plan) -> PlanRevision {
        let mut removed_ids = Vec::new();
        let mut replaced_ids = Vec::new();
        for old in &base.items {
            match next.items.iter().find(|item| item.id == old.id) {
                None => removed_ids.push(old.id.clone()),
                Some(new) if new != old => replaced_ids.push(old.id.clone()),
                Some(_) => {}
            }
        }
        let snapshot = serde_json::to_vec(&next.to_value()).unwrap_or_default();
        PlanRevision {
            plan_id: plan_id.into(),
            revision: base.revision().saturating_add(1),
            base_revision: base.revision(),
            snapshot_digest: pet_kernel::canonical::sha256_digest(&snapshot),
            changed: base != next,
            removed_ids,
            replaced_ids,
            created_by_turn: None,
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Plan {
    pub items: Vec<PlanItem>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub limits: Option<PlanLimits>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub revision: Option<u64>,
}

impl Plan {
    /// Reads a snapshot back — the bytes of a `plan.update` answer, as the log holds them.
    ///
    /// This is the reader every projection uses, so a panel, a compaction and a recovery pass
    /// cannot disagree about the shape: there is one parser and one snapshot.
    pub fn parse(snapshot: &str) -> Result<Plan, PlanError> {
        let value: Value = serde_json::from_str(snapshot)
            .map_err(|error| PlanError(format!("a plan snapshot must be JSON: {error}")))?;
        let items = value
            .get("items")
            .and_then(Value::as_array)
            .ok_or_else(|| PlanError("a plan snapshot must carry an `items` array".to_string()))?;
        let mut plan = Plan::default();
        // A declared set of bounds is part of the snapshot; a malformed one is an unreadable
        // snapshot, not a step that gets skipped. No declaration stays `None` — the reader does
        // not fill in the current numbers, because that would be a claim the record never made.
        if let Some(limits) = value.get("limits") {
            plan.limits = Some(
                serde_json::from_value::<PlanLimits>(limits.clone()).map_err(|error| {
                    PlanError(format!(
                        "a plan snapshot's `limits` must be maxItems/maxItemChars/maxIdChars: {error}"
                    ))
                })?,
            );
        }
        plan.revision = value.get("revision").and_then(Value::as_u64);
        for item in items {
            let text = item
                .get("text")
                .and_then(Value::as_str)
                .ok_or_else(|| PlanError("every plan item needs `text`".to_string()))?;
            let status = item
                .get("status")
                .and_then(Value::as_str)
                .and_then(PlanStatus::parse)
                .ok_or_else(|| {
                    PlanError(format!(
                        "a plan item's status must be pending, in_progress or completed (got {})",
                        item.get("status").cloned().unwrap_or(Value::Null)
                    ))
                })?;
            let id = match item.get("id").and_then(Value::as_str) {
                Some(id) => id.to_string(),
                None => (plan.items.len() + 1).to_string(),
            };
            plan.items.push(PlanItem {
                id,
                text: text.to_string(),
                status,
            });
        }
        Ok(plan)
    }

    /// The plan a branch's log holds: the last snapshot wins.
    ///
    /// The fold is deliberately strict: a snapshot that cannot be read is an error, not a step
    /// that is skipped. A projection that silently ignored it would draw a plan the log no
    /// longer holds and say nothing about the difference.
    pub fn latest<'a>(
        snapshots: impl IntoIterator<Item = &'a str>,
    ) -> Result<Option<Plan>, PlanError> {
        let mut plan = None;
        for snapshot in snapshots {
            plan = Some(Plan::parse(snapshot)?);
        }
        Ok(plan)
    }

    /// The canonical snapshot: what the answer carries and what a reader parses.
    ///
    /// `limits` is included only when this plan knows them (`Some`). A plan read from a snapshot
    /// written before the declaration round-trips without one: adding the current numbers there
    /// would rewrite a record into claiming bounds it never stated.
    pub fn to_value(&self) -> Value {
        let mut snapshot = json!({
            "items": self
                .items
                .iter()
                .map(|item| json!({
                    "id": item.id,
                    "text": item.text,
                    "status": item.status.as_str(),
                }))
                .collect::<Vec<Value>>(),
        });
        if let Some(limits) = self.limits {
            snapshot["limits"] = serde_json::to_value(limits).unwrap_or(Value::Null);
        }
        if let Some(revision) = self.revision {
            snapshot["revision"] = Value::from(revision);
        }
        snapshot
    }

    pub fn revision(&self) -> u64 {
        self.revision.unwrap_or(0)
    }

    pub fn counts(&self) -> PlanCounts {
        let mut counts = PlanCounts {
            total: self.items.len(),
            ..PlanCounts::default()
        };
        for item in &self.items {
            match item.status {
                PlanStatus::Pending => counts.pending += 1,
                PlanStatus::InProgress => counts.in_progress += 1,
                PlanStatus::Completed => counts.completed += 1,
            }
        }
        counts
    }

    pub fn completion(&self) -> PlanCompletion {
        if self.items.is_empty() {
            return PlanCompletion::Empty;
        }
        let open = self
            .items
            .iter()
            .filter(|item| item.status != PlanStatus::Completed)
            .count();
        if open == 0 {
            PlanCompletion::AllCompletedByModel
        } else {
            PlanCompletion::Remaining { open }
        }
    }

    /// The plan as a person reads it, one line per item.
    pub fn render(&self) -> String {
        if self.items.is_empty() {
            return "the plan is empty".to_string();
        }
        self.items
            .iter()
            .enumerate()
            .map(|(index, item)| format!("{}. [{}] {}", index + 1, item.status.as_str(), item.text))
            .collect::<Vec<String>>()
            .join("\n")
    }
}

/// The items a call asked to record, validated field by field.
///
/// The array is the *whole* plan: an update replaces the previous snapshot rather than editing
/// it, because a partial edit would need a read-modify-write against a log the tool cannot see.
pub fn plan_from_arguments(arguments: &Value) -> Result<Plan, ToolError> {
    if let Some(object) = arguments.as_object() {
        for key in object.keys() {
            if key != "items" {
                return Err(ToolError::invalid_input(format!(
                    "plan.update: {key} is not an argument of this tool. It takes `items`, the \
                     whole plan: [{{\"id\": \"1\", \"text\": \"…\", \"status\": \"pending\"}}]"
                )));
            }
        }
    }
    let items = arguments
        .get("items")
        .and_then(Value::as_array)
        .ok_or_else(|| {
            ToolError::invalid_input(
                "plan.update: items must be an array of the whole plan (pass [] to clear it)",
            )
        })?;
    if items.len() > PLAN_MAX_ITEMS {
        return Err(ToolError::invalid_input(format!(
            "plan.update: a plan holds at most {PLAN_MAX_ITEMS} items (got {}); a longer list is \
             a transcript, not a plan",
            items.len()
        )));
    }
    // This function *is* the validation, so the plan it returns declares the bounds it applied:
    // the snapshot it becomes is how a reader on the other side of the wire learns them.
    let mut plan = Plan {
        limits: Some(PlanLimits::CURRENT),
        ..Plan::default()
    };
    let mut seen: Vec<String> = Vec::new();
    for (index, item) in items.iter().enumerate() {
        let Some(object) = item.as_object() else {
            return Err(ToolError::invalid_input(format!(
                "plan.update: item {index} must be an object with `text` and `status` (got {item})"
            )));
        };
        for key in object.keys() {
            if !["id", "text", "status"].contains(&key.as_str()) {
                return Err(ToolError::invalid_input(format!(
                    "plan.update: item {index} carries {key}, which is not an item field \
                     (`id`, `text`, `status`)"
                )));
            }
        }
        let text = object
            .get("text")
            .and_then(Value::as_str)
            .ok_or_else(|| {
                ToolError::invalid_input(format!(
                    "plan.update: item {index} needs `text` as a string"
                ))
            })?
            .trim();
        if text.is_empty() {
            return Err(ToolError::invalid_input(format!(
                "plan.update: item {index} has empty `text`; an item the model cannot state is \
                 not a step anyone can check"
            )));
        }
        if text.chars().count() > PLAN_ITEM_MAX_CHARS {
            return Err(ToolError::invalid_input(format!(
                "plan.update: item {index} text is {} characters; the limit is \
                 {PLAN_ITEM_MAX_CHARS}",
                text.chars().count()
            )));
        }
        let status = object
            .get("status")
            .and_then(Value::as_str)
            .and_then(PlanStatus::parse)
            .ok_or_else(|| {
                ToolError::invalid_input(format!(
                    "plan.update: item {index} status must be pending, in_progress or completed \
                     (got {})",
                    object.get("status").cloned().unwrap_or(Value::Null)
                ))
            })?;
        let id = match object.get("id") {
            None | Some(Value::Null) => (index + 1).to_string(),
            Some(value) => {
                let id = value.as_str().ok_or_else(|| {
                    ToolError::invalid_input(format!(
                        "plan.update: item {index} `id` must be a string (got {value})"
                    ))
                })?;
                if id.trim().is_empty() || id.chars().count() > PLAN_ID_MAX_CHARS {
                    return Err(ToolError::invalid_input(format!(
                        "plan.update: item {index} `id` must be 1..={PLAN_ID_MAX_CHARS} \
                         characters and not blank"
                    )));
                }
                id.to_string()
            }
        };
        if seen.contains(&id) {
            return Err(ToolError::invalid_input(format!(
                "plan.update: two items share the id {id:?}; a status has to name exactly one item"
            )));
        }
        seen.push(id.clone());
        plan.items.push(PlanItem {
            id,
            text: text.to_string(),
            status,
        });
    }
    Ok(plan)
}

/// The plan, as one branch's log holds it.
pub struct PlanUpdate;

impl Tool for PlanUpdate {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: PLAN_TOOL.to_string(),
            implementation_version: PLAN_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            // It writes no file, but it does change the plan: the record it answers with *is*
            // the new state, so two calls in flight at once are two whole snapshots racing for
            // "the last one wins".
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 5_000,
            max_output_bytes: PLAN_ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description: "Use for tasks with 3 or more steps or multiple turns. Skip tasks a \
                          single reply can finish. Update after each step and finish with all completed. \
                          `items` replaces the whole list; each entry has `text` and `status` \
                          (pending, in_progress or completed). Marking items completed is your claim \
                          about your own work, not proof. It does not finish the turn."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["items"],
                "properties": {
                    "items": {
                        "type": "array",
                        "maxItems": PLAN_MAX_ITEMS,
                        "description": "The whole plan, in order. An update replaces the previous \
                                        version; pass [] to clear it.",
                        "items": {
                            "type": "object",
                            "required": ["text", "status"],
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "Optional stable id; defaults to the item's \
                                                    position. Two items cannot share one."
                                },
                                "text": {
                                    "type": "string",
                                    "description": format!(
                                        "One step, at most {PLAN_ITEM_MAX_CHARS} characters."
                                    )
                                },
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "in_progress", "completed"]
                                }
                            }
                        }
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        // The whole list is validated before anything is recorded, and `execute` reads the same
        // arguments through the same function: what was authorized is what is written.
        plan_from_arguments(arguments)?;
        let observation = TargetObservation {
            normalized: format!(
                "{PLAN_TOOL}:{}/{}",
                ctx.identity.session_id, ctx.identity.branch_id
            ),
            target_kind: TargetKind::Unknown,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(format!(
                "plan:{}/{}",
                ctx.identity.session_id, ctx.identity.branch_id
            )),
        };
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        // An update replaces the plan with a whole snapshot, so it cannot be made stale by
        // another one: the later record wins by sequence, which is the rule the projection uses.
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let plan = match plan_from_arguments(&prepared.arguments) {
                Ok(plan) => plan,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            let counts = plan.counts();
            let completion = plan.completion();
            let mut summary = match completion {
                PlanCompletion::Empty => "the plan is empty".to_string(),
                PlanCompletion::Remaining { open } => format!(
                    "{} item(s): {} in progress, {} pending, {} completed; {open} still open",
                    counts.total, counts.in_progress, counts.pending, counts.completed
                ),
                PlanCompletion::AllCompletedByModel => format!(
                    "{} item(s), all marked completed by the model — that is a claim about its \
                     own work, not a verification; the turn is settled by evidence, so keep \
                     verifying or say what is still blocked",
                    counts.total
                ),
            };
            if matches!(completion, PlanCompletion::AllCompletedByModel) {
                summary.push_str(" (completion basis: model_claim)");
            }
            // The answer's bytes are the canonical snapshot: the durable record of this turn
            // carries them, and every projection parses them with `Plan::parse`.
            let snapshot = plan.to_value();
            let body = serde_json::to_vec_pretty(&snapshot).unwrap_or_default();
            let details = json!({
                "scope": {
                    "sessionId": ctx.identity.session_id,
                    "branchId": ctx.identity.branch_id,
                },
                "plan": snapshot,
                // Same declaration as the snapshot carries, for a consumer that reads the
                // details without parsing the body.
                "limits": PlanLimits::CURRENT,
                "counts": counts,
                "completion": match completion {
                    PlanCompletion::Empty => "empty",
                    PlanCompletion::Remaining { .. } => "remaining",
                    PlanCompletion::AllCompletedByModel => "all_completed_by_model",
                },
                // The one place a consumer may read how a completion claim is grounded.
                "completionBasis": completion.basis(),
                "verificationEvidence": false,
            });
            let mut execution = ToolExecution::succeeded(summary, body);
            execution.side_effect_started = false;
            execution.details = Some(details);
            execution
        })
    }
}
