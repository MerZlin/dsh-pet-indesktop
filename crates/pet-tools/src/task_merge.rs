use crate::tasks::TaskControl;
use pet_kernel::{
    event::{EffectClass, RiskLevel, TargetKind, VersionState},
    ports::{
        ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool,
        ToolContext, ToolDescriptor, ToolError, ToolExecution,
    },
    CancelToken, ErrorClass, Identity,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::sync::Arc;

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MergeProposal {
    pub digest: String,
    pub paths: Vec<String>,
    pub conflicts: Vec<Value>,
}

pub struct TaskMerge(pub Arc<dyn TaskControl>);
impl Tool for TaskMerge {
    fn rewind_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        let digest = prepared.arguments["planDigest"]
            .as_str()
            .ok_or_else(|| ToolError::invalid_input("planDigest required"))?;
        self.0
            .recheck_merge(&ctx.identity, digest)
            .map_err(ToolError::invalid_input)?;
        let proposal = self
            .0
            .merge_proposal(&ctx.identity, digest)
            .map_err(ToolError::invalid_input)?;
        proposal
            .paths
            .iter()
            .map(|path| {
                crate::ensure_inside_workspace(path, ctx)?;
                Ok(crate::observe_file(path))
            })
            .collect()
    }

    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor { name:"task.merge".into(), implementation_version:"task.merge/1".into(), effect_class:EffectClass::Write, risk_level:RiskLevel::Medium, read_only:false, concurrent_safe:false, timeout_ms:30_000, max_output_bytes:pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64, approval_requirement:ApprovalRequirement::OnMutation,
            description:"Commit a frozen child artifact merge into this parent workspace. Approval binds planDigest; stale parent bytes, changed child sources or conflicting candidates are never overwritten. Parent verification runs afterwards.".into(),
            parameters:json!({"type":"object","required":["planDigest"],"properties":{"planDigest":{"type":"string"}}}) }
    }
    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let digest = arguments["planDigest"]
            .as_str()
            .ok_or_else(|| ToolError::invalid_input("planDigest required"))?;
        let proposal = self
            .0
            .merge_proposal(&ctx.identity, digest)
            .map_err(ToolError::invalid_input)?;
        for path in &proposal.paths {
            crate::ensure_inside_workspace(path, ctx)?;
        }
        let root = crate::workspace_text(ctx);
        crate::build_prepared(
            &self.descriptor(),
            crate::operation_id(ctx)?,
            arguments,
            TargetObservation {
                normalized: root.clone(),
                target_kind: TargetKind::Directory,
                version_state: VersionState::Present,
                version: Some(digest.into()),
                object_identity: Some(root),
            },
            None,
        )
    }
    fn recheck(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let digest = prepared.arguments["planDigest"]
            .as_str()
            .ok_or_else(|| ToolError::invalid_input("planDigest required"))?;
        self.0
            .recheck_merge(&ctx.identity, digest)
            .map_err(ToolError::invalid_input)?;
        Ok(RecheckOutcome {
            matched: true,
            mismatch_class: None,
            observed_version: Some(digest.into()),
        })
    }
    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before merge");
            }
            let root = crate::workspace_text(&ctx);
            let limits = crate::workspace_changes::ScanLimits::default();
            let before = crate::workspace_changes::scan(&root, &limits, &cancel);
            let mut execution = self.0.commit_merge(
                &ctx.identity,
                prepared.arguments["planDigest"]
                    .as_str()
                    .unwrap_or_default(),
            );
            let after = crate::workspace_changes::scan(&root, &limits, &cancel);
            let changes = crate::workspace_changes::changes(
                "task.merge",
                &prepared.operation_id,
                &before,
                &after,
            );
            let mut details = execution.details.take().unwrap_or_else(|| json!({}));
            details[pet_kernel::artifacts::WORKSPACE_CHANGES_KEY] =
                serde_json::to_value(changes).expect("workspace changes");
            execution.details = Some(details);
            execution
        })
    }
}

pub fn parent_turn(identity: &Identity) -> Result<&str, String> {
    identity
        .turn_id
        .as_deref()
        .ok_or_else(|| "merge requires parent turn identity".into())
}
