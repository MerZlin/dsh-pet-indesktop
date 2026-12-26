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

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeliveryCheckStatus {
    Pending,
    Addressed,
    Blocked,
}

impl DeliveryCheckStatus {
    fn parse(text: &str) -> Option<DeliveryCheckStatus> {
        match text {
            "pending" => Some(DeliveryCheckStatus::Pending),
            "addressed" => Some(DeliveryCheckStatus::Addressed),
            "blocked" => Some(DeliveryCheckStatus::Blocked),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            DeliveryCheckStatus::Pending => "pending",
            DeliveryCheckStatus::Addressed => "addressed",
            DeliveryCheckStatus::Blocked => "blocked",
        }
    }
}

/// One result a complex task must deliver, stated beside the execution steps.
///
/// `status` and `evidence` are **model claims**: a check marked `addressed` says the model
/// reports a result and names what it observed, never that an independent check passed. The
/// list is optional and shares [`PlanLimits`] with `items`, so a simple task can omit it
/// without another interaction or model round. A blank `evidence` string is read as no
/// evidence, the same as omitting it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeliveryCheck {
    pub id: String,
    pub requirement: String,
    #[serde(default = "delivery_check_required_by_default")]
    pub required: bool,
    pub status: DeliveryCheckStatus,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub evidence: Option<String>,
}

fn delivery_check_required_by_default() -> bool {
    true
}

/// The bounds `plan.update` enforced, declared in the snapshot it answers with.
///
/// `deliveryChecks` shares these bounds: at most `max_items` checks, with `requirement` and
/// `evidence` bounded by `max_item_chars` and `id` by `max_id_chars`. There is one set of
/// limits because there is one snapshot with one declaration.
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
    /// The plan has no items and no delivery checks, which is a fact about the plan, not about
    /// the task.
    Empty,
    /// Steps or required delivery checks are still open.
    Remaining { open: usize },
    /// Every step is marked completed and every required delivery check addressed *by the
    /// model*. Optional enhancements may remain open.
    AllCompletedByModel,
    /// Only delivery checks are recorded and every required one is marked addressed *by the
    /// model*. Optional enhancements may remain open.
    RequiredChecksAddressedByModel,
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
            changed: base.items != next.items
                || base.limits != next.limits
                || base.delivery_checks != next.delivery_checks,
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
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub delivery_checks: Vec<DeliveryCheck>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub limits: Option<PlanLimits>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub revision: Option<u64>,
}

/// Reads one delivery check from its wire object.
///
/// Both `plan.update` arguments and a stored snapshot go through this function, so the
/// accepted fields, their defaults and their bounds have one implementation.
fn delivery_check_from_value(index: usize, value: &Value) -> Result<DeliveryCheck, String> {
    let Some(object) = value.as_object() else {
        return Err(format!(
            "delivery check {index} must be an object with `requirement` and `status` (got {value})"
        ));
    };
    for key in object.keys() {
        if !["id", "requirement", "required", "status", "evidence"].contains(&key.as_str()) {
            return Err(format!(
                "delivery check {index} carries {key}, which is not a check field (`id`, \
                 `requirement`, `required`, `status`, `evidence`)"
            ));
        }
    }
    let requirement = object
        .get("requirement")
        .and_then(Value::as_str)
        .ok_or_else(|| format!("delivery check {index} needs `requirement` as a string"))?
        .trim();
    if requirement.is_empty() {
        return Err(format!(
            "delivery check {index} has empty `requirement`; a result the model cannot state is \
             not one anyone can check"
        ));
    }
    if requirement.chars().count() > PLAN_ITEM_MAX_CHARS {
        return Err(format!(
            "delivery check {index} requirement is {} characters; the limit is \
             {PLAN_ITEM_MAX_CHARS}",
            requirement.chars().count()
        ));
    }
    let status = object
        .get("status")
        .and_then(Value::as_str)
        .and_then(DeliveryCheckStatus::parse)
        .ok_or_else(|| {
            format!(
                "delivery check {index} status must be pending, addressed or blocked (got {})",
                object.get("status").cloned().unwrap_or(Value::Null)
            )
        })?;
    let required = match object.get("required") {
        None | Some(Value::Null) => true,
        Some(Value::Bool(value)) => *value,
        Some(other) => {
            return Err(format!(
                "delivery check {index} `required` must be a boolean (got {other})"
            ))
        }
    };
    let evidence = match object.get("evidence") {
        None | Some(Value::Null) => None,
        Some(Value::String(text)) => {
            let text = text.trim();
            if text.is_empty() {
                None
            } else if text.chars().count() > PLAN_ITEM_MAX_CHARS {
                return Err(format!(
                    "delivery check {index} evidence is {} characters; the limit is \
                     {PLAN_ITEM_MAX_CHARS}",
                    text.chars().count()
                ));
            } else {
                Some(text.to_string())
            }
        }
        Some(other) => {
            return Err(format!(
                "delivery check {index} `evidence` must be a string (got {other})"
            ))
        }
    };
    let id = match object.get("id") {
        None | Some(Value::Null) => (index + 1).to_string(),
        Some(Value::String(id)) => {
            if id.trim().is_empty() || id.chars().count() > PLAN_ID_MAX_CHARS {
                return Err(format!(
                    "delivery check {index} `id` must be 1..={PLAN_ID_MAX_CHARS} characters and \
                     not blank"
                ));
            }
            id.clone()
        }
        Some(other) => {
            return Err(format!(
                "delivery check {index} `id` must be a string (got {other})"
            ))
        }
    };
    Ok(DeliveryCheck {
        id,
        requirement: requirement.to_string(),
        required,
        status,
        evidence,
    })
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
        if let Some(checks) = value.get("deliveryChecks") {
            let checks = checks.as_array().ok_or_else(|| {
                PlanError("a plan snapshot's `deliveryChecks` must be an array".to_string())
            })?;
            let mut seen: Vec<String> = Vec::new();
            for (index, check) in checks.iter().enumerate() {
                let check = delivery_check_from_value(index, check)
                    .map_err(|message| PlanError(format!("a plan snapshot: {message}")))?;
                if seen.contains(&check.id) {
                    return Err(PlanError(format!(
                        "a plan snapshot's delivery checks share the id {:?}",
                        check.id
                    )));
                }
                seen.push(check.id.clone());
                plan.delivery_checks.push(check);
            }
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
        if !self.delivery_checks.is_empty() {
            snapshot["deliveryChecks"] = Value::Array(
                self.delivery_checks
                    .iter()
                    .map(|check| {
                        let mut entry = json!({
                            "id": check.id,
                            "requirement": check.requirement,
                            "required": check.required,
                            "status": check.status.as_str(),
                        });
                        if let Some(evidence) = &check.evidence {
                            entry["evidence"] = Value::from(evidence.clone());
                        }
                        entry
                    })
                    .collect(),
            );
        }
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
        if self.items.is_empty() && self.delivery_checks.is_empty() {
            return PlanCompletion::Empty;
        }
        let open_items = self
            .items
            .iter()
            .filter(|item| item.status != PlanStatus::Completed)
            .count();
        let open_required = self
            .delivery_checks
            .iter()
            .filter(|check| check.required && check.status != DeliveryCheckStatus::Addressed)
            .count();
        let open = open_items + open_required;
        if open > 0 {
            PlanCompletion::Remaining { open }
        } else if self.items.is_empty() {
            PlanCompletion::RequiredChecksAddressedByModel
        } else {
            PlanCompletion::AllCompletedByModel
        }
    }

    /// The current effective delivery checks, split into required results and optional
    /// enhancements.
    ///
    /// The references are the stored [`DeliveryCheck`] values themselves — id, requirement,
    /// status and evidence intact, with no second projection type. Optional checks are
    /// enhancements and must not drive rework; an `addressed` status is still only the
    /// model's claim, never independent verification.
    pub fn effective_delivery_checks(&self) -> (Vec<&DeliveryCheck>, Vec<&DeliveryCheck>) {
        let (required, optional): (Vec<&DeliveryCheck>, Vec<&DeliveryCheck>) = self
            .delivery_checks
            .iter()
            .partition(|check| check.required);
        (required, optional)
    }

    /// The one-line summary `plan.update` answers with.
    ///
    /// It says which parts exist (execution steps, delivery requirements, or neither) and
    /// never promotes a model status claim into verification.
    pub fn summary(&self) -> String {
        let counts = self.counts();
        let completion = self.completion();
        let check_total = self.delivery_checks.len();
        let check_pending = self
            .delivery_checks
            .iter()
            .filter(|check| check.status == DeliveryCheckStatus::Pending)
            .count();
        let check_addressed = self
            .delivery_checks
            .iter()
            .filter(|check| check.status == DeliveryCheckStatus::Addressed)
            .count();
        let check_blocked = self
            .delivery_checks
            .iter()
            .filter(|check| check.status == DeliveryCheckStatus::Blocked)
            .count();
        let check_required = self
            .delivery_checks
            .iter()
            .filter(|check| check.required)
            .count();
        let check_optional = check_total - check_required;
        let open_items = counts.pending + counts.in_progress;
        let checks_phrase = format!(
            "{check_total} delivery check(s): {check_pending} pending, {check_addressed} \
             addressed, {check_blocked} blocked ({check_required} required, {check_optional} \
             optional; model claims, not verification)"
        );
        let mut summary = if self.items.is_empty() && self.delivery_checks.is_empty() {
            "the plan is empty".to_string()
        } else if self.items.is_empty() {
            format!("no execution steps; {checks_phrase}")
        } else {
            let steps = if open_items == 0 {
                format!(
                    "{} item(s), all marked completed by the model — that is a claim about its \
                     own work, not a verification; the turn is settled by evidence, so keep \
                     verifying or say what is still blocked",
                    counts.total
                )
            } else {
                format!(
                    "{} item(s): {} in progress, {} pending, {} completed; {open_items} still \
                     open",
                    counts.total, counts.in_progress, counts.pending, counts.completed
                )
            };
            if check_total == 0 {
                steps
            } else {
                format!("{steps}; {checks_phrase}")
            }
        };
        if matches!(
            completion,
            PlanCompletion::AllCompletedByModel | PlanCompletion::RequiredChecksAddressedByModel
        ) {
            if matches!(completion, PlanCompletion::RequiredChecksAddressedByModel) {
                summary.push_str(
                    " — check status is a model claim, not a verification; the turn is settled \
                     by evidence",
                );
            }
            summary.push_str(" (completion basis: model_claim)");
        }
        summary
    }

    /// The plan as a person reads it, one line per item, then the delivery checks when any.
    pub fn render(&self) -> String {
        if self.items.is_empty() && self.delivery_checks.is_empty() {
            return "the plan is empty".to_string();
        }
        let mut lines: Vec<String> = self
            .items
            .iter()
            .enumerate()
            .map(|(index, item)| format!("{}. [{}] {}", index + 1, item.status.as_str(), item.text))
            .collect();
        if !self.delivery_checks.is_empty() {
            if !lines.is_empty() {
                lines.push(String::new());
            }
            lines.push("Delivery checks:".to_string());
            for (index, check) in self.delivery_checks.iter().enumerate() {
                let required = if check.required {
                    "required"
                } else {
                    "optional"
                };
                let evidence = match &check.evidence {
                    Some(evidence) => format!(" — evidence: {evidence}"),
                    None => String::new(),
                };
                lines.push(format!(
                    "{}. [{}] ({required}) {}{}",
                    index + 1,
                    check.status.as_str(),
                    check.requirement,
                    evidence
                ));
            }
        }
        lines.join("\n")
    }

    /// The text a live context block carries for this plan: the server-computed digest of the
    /// revision's snapshot, then the plan as it is rendered here.
    ///
    /// The digest and not the revision counter, because this text is also the rule for "the
    /// same plan": two updates that record the same items produce the same snapshot digest and
    /// the same rendering, so the writer can leave the block alone instead of rewriting the
    /// cached head every time the model repeats itself. A changed digest is exactly a changed
    /// plan.
    ///
    /// The revision is the one [`PlanRevision::between`] derived from the durable history, not
    /// anything the call stated about itself: a snapshot the model hands in carries no revision,
    /// and the server's answer is the only version number here.
    ///
    /// `None` is "there is no plan to carry" — an empty plan has been cleared, and the writer
    /// retires the block rather than rendering a line that says nothing.
    pub fn live_block_value(&self, revision: &PlanRevision) -> Option<String> {
        if self.items.is_empty() && self.delivery_checks.is_empty() {
            return None;
        }
        Some(format!(
            "plan snapshot {}\n{}",
            revision.snapshot_digest,
            self.render()
        ))
    }
}

/// Applies one `plan.update` call over the plan already on record.
///
/// `items` keeps its whole-list replacement semantics. `deliveryChecks` replaces the whole
/// check list only when the argument is present: omitting the key keeps the checks already on
/// record, an explicit `[]` clears them, and a full array replaces them. The merge lives here
/// so the loop and direct callers cannot disagree about what an omitted argument means.
pub fn apply_plan_update(arguments: &Value, prior: &Plan) -> Result<Plan, ToolError> {
    let mut next = plan_from_arguments(arguments)?;
    if !arguments
        .as_object()
        .is_some_and(|object| object.contains_key("deliveryChecks"))
    {
        next.delivery_checks = prior.delivery_checks.clone();
    }
    Ok(next)
}

/// The items a call asked to record, validated field by field.
///
/// The array is the *whole* plan: an update replaces the previous snapshot rather than editing
/// it, because a partial edit would need a read-modify-write against a log the tool cannot see.
pub fn plan_from_arguments(arguments: &Value) -> Result<Plan, ToolError> {
    if let Some(object) = arguments.as_object() {
        for key in object.keys() {
            if !["items", "deliveryChecks"].contains(&key.as_str()) {
                return Err(ToolError::invalid_input(format!(
                    "plan.update: {key} is not an argument of this tool. It takes `items`, the \
                     whole plan: [{{\"id\": \"1\", \"text\": \"…\", \"status\": \"pending\"}}], \
                     and optionally `deliveryChecks`"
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
    if let Some(checks) = arguments.get("deliveryChecks") {
        let checks = checks.as_array().ok_or_else(|| {
            ToolError::invalid_input(
                "plan.update: deliveryChecks must be an array of the whole check list (omit it \
                 for no checks)",
            )
        })?;
        if checks.len() > PLAN_MAX_ITEMS {
            return Err(ToolError::invalid_input(format!(
                "plan.update: a plan holds at most {PLAN_MAX_ITEMS} delivery checks (got {}); a \
                 longer list is a transcript, not a check list",
                checks.len()
            )));
        }
        let mut seen: Vec<String> = Vec::new();
        for (index, check) in checks.iter().enumerate() {
            let check = delivery_check_from_value(index, check)
                .map_err(|message| ToolError::invalid_input(format!("plan.update: {message}")))?;
            if seen.contains(&check.id) {
                return Err(ToolError::invalid_input(format!(
                    "plan.update: two delivery checks share the id {:?}; a check status has to \
                     name exactly one check",
                    check.id
                )));
            }
            seen.push(check.id.clone());
            plan.delivery_checks.push(check);
        }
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
                          single reply can finish. Update after each step; finish with all \
                          completed. For complex tasks use `items` for execution steps and \
                          `deliveryChecks` for required results, how components fit together, \
                          actual evidence and unfinished items. `items` replaces the whole list; \
                          each entry has `text` and `status` (pending, in_progress or completed). \
                          `deliveryChecks` (optional): omit it to keep the existing checks, pass \
                          [] to clear them, or pass the whole new list to replace them; each \
                          entry has `requirement`, `status` (pending, addressed or blocked), \
                          `required` (default true; false for an optional enhancement) and \
                          optional `evidence` naming the artifact, command or observation. Check \
                          status and evidence are your claims, not independent verification. \
                          Marking completed is your claim, not proof. It doesn't finish the turn."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["items"],
                "properties": {
                    "items": {
                        "type": "array",
                        "maxItems": PLAN_MAX_ITEMS,
                        "description": "Whole plan in order; replaces previous version. Pass [] to \
                                        clear.",
                        "items": {
                            "type": "object",
                            "required": ["text", "status"],
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "Optional stable id; defaults to position. \
                                                    Must be unique."
                                },
                                "text": {
                                    "type": "string",
                                    "description": format!(
                                        "One step, max {PLAN_ITEM_MAX_CHARS} chars."
                                    )
                                },
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "in_progress", "completed"]
                                }
                            }
                        }
                    },
                    "deliveryChecks": {
                        "type": "array",
                        "maxItems": PLAN_MAX_ITEMS,
                        "description": "Optional for complex tasks: required results, component \
                                        relationships, actual evidence and unfinished items. \
                                        Omit to keep existing checks; [] clears them; a full \
                                        array replaces them. Omit on simple tasks.",
                        "items": {
                            "type": "object",
                            "required": ["requirement", "status"],
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "Optional stable id; defaults to position. \
                                                    Must be unique."
                                },
                                "requirement": {
                                    "type": "string",
                                    "description": format!(
                                        "One required result or relationship, max \
                                         {PLAN_ITEM_MAX_CHARS} chars."
                                    )
                                },
                                "required": {
                                    "type": "boolean",
                                    "description": "Default true; false marks an optional \
                                                    enhancement."
                                },
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "addressed", "blocked"],
                                    "description": "Model claim, not independent verification."
                                },
                                "evidence": {
                                    "type": "string",
                                    "description": format!(
                                        "Optional actual artifact, command or observation \
                                         reference, max {PLAN_ITEM_MAX_CHARS} chars."
                                    )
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
            let summary = plan.summary();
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
                    PlanCompletion::RequiredChecksAddressedByModel => {
                        "required_checks_addressed_by_model"
                    }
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
