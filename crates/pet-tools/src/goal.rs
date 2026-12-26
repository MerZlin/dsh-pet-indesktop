use std::sync::Arc;

use pet_kernel::event::{EffectClass, ErrorClass, RiskLevel, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool,
    ToolContext, ToolDescriptor, ToolError, ToolExecution, ToolRegistry,
};
use pet_kernel::CancelToken;
use serde::Deserialize;
use serde_json::{json, Value};

use crate::goal_criteria;

pub trait GoalControl: Send + Sync {
    fn basis_event(&self, ctx: &ToolContext, basis: &str) -> Result<String, String>;
    fn create(&self, ctx: &ToolContext, goal: NewGoal<'_>) -> Result<Value, String>;
    fn update(&self, ctx: &ToolContext, change: GoalChange) -> Result<Value, String>;
    /// The Goal-service goal records this workspace holds, as the model may read them back.
    ///
    /// A model that has to name an id it was given once will sooner or later name it wrong,
    /// and a refusal alone leaves it with nothing to do but retry the same wrong string.
    fn list(&self, ctx: &ToolContext) -> Result<Value, String>;
    /// One goal in full: what state it is in, what the engine will do next, and which
    /// acceptance criteria still lack evidence.
    ///
    /// `goal.list` answers "which goal is this"; deciding between submitting, pausing and
    /// closing needs the record behind it, and the alternative to reading it is the model
    /// guessing at why a goal is not finishing.
    fn read(&self, ctx: &ToolContext, goal_id: &str) -> Result<Value, String>;
}

pub struct NewGoal<'a> {
    pub objective: &'a str,
    pub basis: &'a str,
    pub basis_event_id: String,
    pub criteria: &'a [Value],
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GoalAction {
    Active,
    Paused,
    Clear,
    SubmitReview,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct GoalChange {
    pub goal_id: String,
    pub status: GoalAction,
    pub evidence: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CreateArgs {
    objective: String,
    basis: String,
    #[serde(default)]
    criteria: Vec<Value>,
}

const TEXT_LIMIT: usize = 1_000;

pub fn register(
    registry: &mut ToolRegistry,
    port: Arc<dyn GoalControl>,
    review_goal: Option<&str>,
) {
    if review_goal.is_none() {
        registry.register(Arc::new(GoalTool {
            create: true,
            review_goal: None,
            port: Arc::clone(&port),
        }));
        // Reading the workspace's goals is offered beside `goal.create` and the ordinary
        // `goal.update`, never to the continuation-bound runner: that runner may only submit
        // its own goal for review, and a tool that invites it to look elsewhere is a tool it
        // would be refused for using.
        registry.register(Arc::new(GoalListTool {
            port: Arc::clone(&port),
        }));
        registry.register(Arc::new(GoalReadTool {
            port: Arc::clone(&port),
        }));
    }
    registry.register(Arc::new(GoalTool {
        create: false,
        review_goal: review_goal.map(str::to_owned),
        port,
    }));
}

struct GoalTool {
    create: bool,
    review_goal: Option<String>,
    port: Arc<dyn GoalControl>,
}

impl GoalTool {
    fn apply(&self, ctx: &ToolContext, arguments: Value) -> Result<Value, String> {
        if self.create {
            let args: CreateArgs = serde_json::from_value(arguments).map_err(|e| e.to_string())?;
            let objective = bounded_text("objective", &args.objective)?;
            let basis = bounded_text("basis", &args.basis)?;
            if args.criteria.len() > goal_criteria::CRITERIA_LIMIT {
                return Err(format!(
                    "criteria may contain at most {} entries",
                    goal_criteria::CRITERIA_LIMIT
                ));
            }
            // Only the host's admitted user text can ground authorization for this tool call.
            let basis_event_id = self.port.basis_event(ctx, basis)?;
            self.port.create(
                ctx,
                NewGoal {
                    objective,
                    basis,
                    basis_event_id,
                    criteria: &args.criteria,
                },
            )
        } else {
            let mut args: GoalChange =
                serde_json::from_value(arguments).map_err(|e| e.to_string())?;
            args.goal_id = bounded_text("goalId", &args.goal_id)?.to_string();
            if let Some(goal_id) = &self.review_goal {
                if args.goal_id != *goal_id || !matches!(args.status, GoalAction::SubmitReview) {
                    return Err("a continuation may only submit its current goal for review".into());
                }
            }
            if let Some(evidence) = &mut args.evidence {
                *evidence = bounded_text("evidence", evidence)?.to_string();
            }
            self.port.update(ctx, args)
        }
    }
}

fn bounded_text<'a>(field: &str, text: &'a str) -> Result<&'a str, String> {
    let text = text.trim();
    if text.is_empty() || text.chars().count() > TEXT_LIMIT {
        return Err(format!("{field} must contain 1 to {TEXT_LIMIT} characters"));
    }
    Ok(text)
}

impl Tool for GoalTool {
    fn descriptor(&self) -> ToolDescriptor {
        let (name, description, parameters) = if self.create {
            (
                "goal.create",
                "When the user asks you to keep working until a condition holds (e.g. 'keep going until', 'do it all the way', 'check until it is right', '不要只汇报一次'), you must call goal.create before starting. Use plan.update for steps within one turn and goal.create for commitment across turns; a plan cannot carry it forward. Skip single-reply tasks; omit criteria you cannot specify (user confirms manually). `basis` must be grounded in this turn's user request: keep key nouns, numbers, names (deliverable/data). Restating or compressing the sentence is fine; a term or number the request never said fails the audit.",
                json!({"type":"object","additionalProperties":false,
                    "required":["objective","basis"],"properties":{
                    "objective":{"type":"string","maxLength":TEXT_LIMIT,"description":"One sentence."},
                    "basis":{"type":"string","maxLength":TEXT_LIMIT,"description":"Request's key terms: deliverable and data named. Paraphrase fine; unsaid terms refused."},
                    "criteria": crate::goal_criteria::criteria_schema()
                }}),
            )
        } else {
            let (description, id, statuses) = match &self.review_goal {
                Some(id) => (
                    "Submit the current goal for acceptance when the work is ready. This does not attest for the user or complete the goal; the engine judges it after the turn settles.",
                    json!({"type":"string","enum":[id]}), json!(["submit_review"]),
                ),
                None => (
                    "Use `submit_review` when work is ready, even awaiting user. Machine criteria checked after turn settles; only user attests manual. `active` resumes model-paused work, `paused` stops temporarily, `clear` closes unfinished goal: active goals keep buying turns — close when stopping, say why in `evidence`. Copy `goalId` exactly from goal.create/goal.list; unknown ids refused with closest. `evidence`: audit note; on `clear`, stopping reason.",
                    json!({"type":"string"}), json!(["active","paused","clear","submit_review"]),
                ),
            };
            (
                "goal.update",
                description,
                json!({"type":"object","additionalProperties":false,
                    "required":["goalId","status"],"properties":{
                    "goalId":id, "status":{"type":"string","enum":statuses},
                    "evidence":{"type":"string","maxLength":TEXT_LIMIT}
                }}),
            )
        };
        ToolDescriptor {
            name: name.into(),
            implementation_version: "1".into(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 5_000,
            max_output_bytes: 4_096,
            approval_requirement: ApprovalRequirement::None,
            description: description.into(),
            parameters,
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        crate::build_prepared(
            &self.descriptor(),
            crate::operation_id(ctx)?,
            arguments,
            TargetObservation {
                normalized: format!(
                    "goal:{}/{}",
                    ctx.identity.session_id, ctx.identity.branch_id
                ),
                target_kind: TargetKind::Unknown,
                version_state: VersionState::Unknown,
                version: None,
                object_identity: None,
            },
            None,
        )
    }

    fn recheck(&self, _: &PreparedCall, _: &ToolContext) -> Result<RecheckOutcome, ToolError> {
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
            match self.apply(&ctx, prepared.arguments.clone()) {
                Ok(value) => ToolExecution::succeeded("goal saved", value.to_string().into_bytes()),
                Err(message) => ToolExecution::not_started(ErrorClass::InvalidInput, message),
            }
        })
    }
}

/// The read side of the goal surface: which goals this workspace holds, and how to reach one.
struct GoalListTool {
    port: Arc<dyn GoalControl>,
}

/// One goal's state in full, for the choice `goal.update` is about to make.
struct GoalReadTool {
    port: Arc<dyn GoalControl>,
}

impl Tool for GoalReadTool {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "goal.read".into(),
            implementation_version: "1".into(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 5_000,
            max_output_bytes: 8_192,
            approval_requirement: ApprovalRequirement::None,
            description: "Read one goal: status, engine next action, criteria lacking evidence. Call before submit_review/paused/clear and closing, so your reason matches what stopped it. Copy `goalId` exactly from goal.create/goal.list/refusal; unknown ids refused with closest.".into(),
            parameters: json!({"type":"object","additionalProperties":false,
                "required":["goalId"],"properties":{
                "goalId":{"type":"string","maxLength":TEXT_LIMIT}
            }}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        crate::build_prepared(
            &self.descriptor(),
            crate::operation_id(ctx)?,
            arguments,
            TargetObservation {
                normalized: format!(
                    "goal:{}/{}",
                    ctx.identity.session_id, ctx.identity.branch_id
                ),
                target_kind: TargetKind::Unknown,
                version_state: VersionState::Unknown,
                version: None,
                object_identity: None,
            },
            None,
        )
    }

    fn recheck(&self, _: &PreparedCall, _: &ToolContext) -> Result<RecheckOutcome, ToolError> {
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
            let goal_id = prepared
                .arguments
                .get("goalId")
                .and_then(Value::as_str)
                .unwrap_or_default();
            let goal_id = match bounded_text("goalId", goal_id) {
                Ok(goal_id) => goal_id,
                Err(message) => {
                    return ToolExecution::not_started(ErrorClass::InvalidInput, message)
                }
            };
            match self.port.read(&ctx, goal_id) {
                Ok(value) => ToolExecution::succeeded("goal read", value.to_string().into_bytes()),
                Err(message) => ToolExecution::not_started(ErrorClass::InvalidInput, message),
            }
        })
    }
}

impl Tool for GoalListTool {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "goal.list".into(),
            implementation_version: "1".into(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 5_000,
            max_output_bytes: 8_192,
            approval_requirement: ApprovalRequirement::None,
            description: "List Goal-service goal records in this workspace: `goalId`, objective, status. Use before goal.update when id isn't at hand, after unknown-id refusal, or to check a goal record's active state. Records come from goal.create or the host Goal service. [live context] goal.objective at revision 0 and goal.steering.* blocks are derived user-message restatements, not Goal-service records; a recorded goal.objective at revision >= 1 reflects a Goal-service goal. Closed goals still appear here with their closed status after their live block retires. goal.read gives one goal's criteria/next action.".into(),
            parameters: json!({"type":"object","additionalProperties":false,"properties":{}}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        crate::build_prepared(
            &self.descriptor(),
            crate::operation_id(ctx)?,
            arguments,
            TargetObservation {
                normalized: format!(
                    "goal:{}/{}",
                    ctx.identity.session_id, ctx.identity.branch_id
                ),
                target_kind: TargetKind::Unknown,
                version_state: VersionState::Unknown,
                version: None,
                object_identity: None,
            },
            None,
        )
    }

    fn recheck(&self, _: &PreparedCall, _: &ToolContext) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        _: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            match self.port.list(&ctx) {
                Ok(value) => ToolExecution::succeeded("goals read", value.to_string().into_bytes()),
                Err(message) => ToolExecution::not_started(ErrorClass::InvalidInput, message),
            }
        })
    }
}
