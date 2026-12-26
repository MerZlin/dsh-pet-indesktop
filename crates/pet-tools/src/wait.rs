//! `wait`: one blocking entry for subtask results and `exec.start` background processes.
//!
//! The tool is thin on purpose: it parses the selector/timeout, asks the host's
//! [`AsyncInputSource`], and renders the readiness. It never polls `task.list`/`exec.list`,
//! never consumes a receipt, and never appends a completion event — the result is delivered by
//! the existing next-request adoption path.

use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::{EffectClass, ErrorClass, RiskLevel, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, AsyncInputKind, AsyncInputSource, AsyncWaitItem, AsyncWaitReadiness,
    AsyncWaitSelector, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool, ToolContext,
    ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::CancelToken;

use crate::{build_prepared, operation_id};

pub const WAIT_TOOL: &str = "wait";
pub const WAIT_VERSION: &str = "wait/1";
pub const DEFAULT_WAIT_TIMEOUT_MS: u64 = 300_000;
pub const MAX_WAIT_TIMEOUT_MS: u64 = 300_000;
const WAIT_ANSWER_BYTES: u64 =
    pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64;

struct WaitCall {
    selector: AsyncWaitSelector,
    timeout_ms: u64,
}

fn parse(arguments: &Value) -> Result<WaitCall, ToolError> {
    let selector = match arguments.get("taskId") {
        None | Some(Value::Null) => AsyncWaitSelector::Any,
        Some(Value::String(id)) if !id.trim().is_empty() => AsyncWaitSelector::Id(id.clone()),
        Some(Value::String(_)) => {
            return Err(ToolError::invalid_input(
                "taskId must name a task or background process; an empty string names nothing",
            ))
        }
        Some(_) => return Err(ToolError::invalid_input("taskId must be a string")),
    };
    let timeout_ms = match arguments.get("timeoutMs") {
        None | Some(Value::Null) => DEFAULT_WAIT_TIMEOUT_MS,
        Some(value) => match value.as_u64() {
            Some(ms) if (1..=MAX_WAIT_TIMEOUT_MS).contains(&ms) => ms,
            Some(ms) if ms > MAX_WAIT_TIMEOUT_MS => {
                return Err(ToolError::invalid_input(format!(
                    "timeoutMs must be less than or equal to {MAX_WAIT_TIMEOUT_MS}"
                )))
            }
            _ => {
                return Err(ToolError::invalid_input(
                    "timeoutMs must be a positive integer",
                ))
            }
        },
    };
    Ok(WaitCall {
        selector,
        timeout_ms,
    })
}

pub struct WaitTool {
    source: std::sync::Arc<dyn AsyncInputSource>,
}

impl WaitTool {
    pub fn new(source: std::sync::Arc<dyn AsyncInputSource>) -> WaitTool {
        WaitTool { source }
    }

    fn descriptor_for(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: WAIT_TOOL.to_string(),
            implementation_version: WAIT_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: false,
            timeout_ms: MAX_WAIT_TIMEOUT_MS,
            max_output_bytes: WAIT_ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description: "Wait until a running background task (task.spawn child or exec.start \
                          process) completes, a child task sends a blocker/finding message, \
                          real user steering arrives, the turn is cancelled, or timeoutMs \
                          elapses. Pass taskId to wait for one specific task id or background \
                          process id (e.g. `bg-1`), or omit it to wait for any. Cancelled/stopped \
                          work and progress-only messages do not wake this call. Waiting does not \
                          poll, does not consume the result, and does not start a new turn: the \
                          result or message is delivered as a normal receipt on the next request."
                .to_string(),
            parameters: json!({
                "type": "object",
                "properties": {
                    "taskId": {
                        "type": "string",
                        "description": "Optional task id from task.spawn or background process id from exec.start. Omit to wait for any."
                    },
                    "timeoutMs": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_WAIT_TIMEOUT_MS,
                        "default": DEFAULT_WAIT_TIMEOUT_MS,
                        "description": "Wait timeout in milliseconds, from 1 through 300000 inclusive. Default: 300000. This limits the wait call, not the background work."
                    }
                }
            }),
        }
    }
}

impl Tool for WaitTool {
    fn descriptor(&self) -> ToolDescriptor {
        self.descriptor_for()
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let _ = parse(arguments)?;
        let scope = format!("{}/{}", ctx.identity.session_id, ctx.identity.branch_id);
        let observation = TargetObservation {
            normalized: format!("{WAIT_TOOL}:{scope}"),
            target_kind: TargetKind::Unknown,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(format!("wait:{scope}")),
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
            let call = match parse(&prepared.arguments) {
                Ok(call) => call,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            let started = Instant::now();
            let readiness = self
                .source
                .wait(
                    &ctx.identity,
                    call.selector,
                    Duration::from_millis(call.timeout_ms),
                    cancel,
                )
                .await;
            let waited_ms = u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX);
            render(readiness, waited_ms)
        })
    }
}

fn render(readiness: AsyncWaitReadiness, waited_ms: u64) -> ToolExecution {
    match readiness {
        AsyncWaitReadiness::Item(item) if item.kind == AsyncInputKind::Unavailable => {
            let reason = if item.summary.trim().is_empty() {
                "the async projection could not be read".to_string()
            } else {
                item.summary.trim().to_string()
            };
            let mut execution = ToolExecution::not_started(
                ErrorClass::InternalError,
                format!(
                    "wait ended: async inputs unavailable ({reason}). Nothing was consumed, so \
                     the same wait can be retried; results that land meanwhile are still \
                     delivered by the next request."
                ),
            );
            execution.details = Some(json!({
                "reason": "unavailable",
                "kind": "unavailable",
                "message": reason,
                "waitedMs": waited_ms,
                "consumesResult": false,
            }));
            execution
        }
        AsyncWaitReadiness::Item(item) => {
            let mut execution = render_item(item, waited_ms);
            execution.side_effect_started = false;
            execution
        }
        other => {
            let (summary, reason, extra) = match other {
                AsyncWaitReadiness::Progress => {
                    ("wait ended: progress".to_string(), "progress", json!({}))
                }
                AsyncWaitReadiness::UserSteer => {
                    ("wait ended: steer".to_string(), "user_steer", json!({}))
                }
                AsyncWaitReadiness::Timeout => {
                    ("wait ended: timeout".to_string(), "timeout", json!({}))
                }
                AsyncWaitReadiness::Interrupted => (
                    "wait ended: interrupted".to_string(),
                    "interrupted",
                    json!({}),
                ),
                AsyncWaitReadiness::Idle => (
                    "wait ended: idle (nothing running to wait for)".to_string(),
                    "idle",
                    json!({}),
                ),
                AsyncWaitReadiness::Unknown => return ToolExecution::not_started(
                    ErrorClass::NotFound,
                    "no task or background process with that id is known in this session/branch",
                ),
                AsyncWaitReadiness::AlreadyWaiting => return ToolExecution::not_started(
                    ErrorClass::InvalidInput,
                    "wait is already running for this session/branch; wait for that call to finish",
                ),
                AsyncWaitReadiness::Item(_) => unreachable!("handled above"),
            };
            let mut details = json!({
                "reason": reason,
                "waitedMs": waited_ms,
            });
            if let (Some(details), Some(extra)) = (details.as_object_mut(), extra.as_object()) {
                for (key, value) in extra {
                    details.insert(key.clone(), value.clone());
                }
            }
            let mut execution = ToolExecution::succeeded(summary.clone(), summary.into_bytes());
            execution.side_effect_started = false;
            execution.details = Some(details);
            execution
        }
    }
}

fn render_item(item: AsyncWaitItem, waited_ms: u64) -> ToolExecution {
    let kind = match item.kind {
        AsyncInputKind::Task => "task",
        AsyncInputKind::Exec => "exec",
        AsyncInputKind::Message => "message",
        AsyncInputKind::Unavailable => "unavailable",
    };
    let mut lines = vec![format!(
        "wait ended: {} {} {}",
        kind, item.task_id, item.status
    )];
    if !item.summary.trim().is_empty() {
        lines.push(format!("summary: {}", item.summary.trim()));
    }
    match &item.receipt {
        Some(receipt) => lines.push(format!(
            "receipt: {receipt} (the next request carries this result; wait did not consume it)"
        )),
        None => lines.push(
            "receipt: already delivered by an earlier request; wait did not repeat delivery"
                .to_string(),
        ),
    }
    if !item.references.is_empty() {
        lines.push(format!("references: {}", item.references.join(", ")));
    }
    let body = lines.join("\n");
    let mut execution = ToolExecution::succeeded(lines[0].clone(), body.into_bytes());
    execution.side_effect_started = false;
    execution.details = Some(json!({
        "reason": "result",
        "kind": kind,
        "taskId": item.task_id,
        "status": item.status,
        "receipt": item.receipt,
        "summary": item.summary,
        "references": item.references,
        "waitedMs": waited_ms,
        "consumesResult": false,
    }));
    execution
}
