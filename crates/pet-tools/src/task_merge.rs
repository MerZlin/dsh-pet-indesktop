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
            description:"Commit a frozen child artifact merge into this workspace. Omit planDigest (or pass an empty string) to freeze the current ready merge plan and use its real planDigest. Approval binds that planDigest; stale parent bytes, changed child sources or conflicts are never overwritten. Parent verification runs afterwards.".into(),
            parameters:json!({"type":"object","properties":{"planDigest":{"type":"string","description":"Merge plan digest to commit; omit or pass empty to freeze the current ready merge plan and use its real digest"}}}) }
    }
    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let Some(input_object) = arguments.as_object() else {
            return Err(ToolError::invalid_input(
                "task.merge arguments must be an object",
            ));
        };
        let supplied_digest = match input_object.get("planDigest") {
            None | Some(Value::Null) => "",
            Some(Value::String(text)) => text.as_str(),
            Some(_) => {
                return Err(ToolError::invalid_input(
                    "planDigest must be a string when provided",
                ));
            }
        };
        let proposal = self
            .0
            .merge_proposal(&ctx.identity, supplied_digest)
            .map_err(ToolError::invalid_input)?;
        if proposal.digest.is_empty() {
            return Err(ToolError::invalid_input(
                "current merge proposal has an empty planDigest",
            ));
        }
        for path in &proposal.paths {
            crate::ensure_inside_workspace(path, ctx)?;
        }
        let mut effective_arguments = arguments.clone();
        let Some(object) = effective_arguments.as_object_mut() else {
            return Err(ToolError::invalid_input(
                "task.merge arguments must be an object",
            ));
        };
        object.insert(
            "planDigest".to_string(),
            Value::String(proposal.digest.clone()),
        );
        let root = crate::workspace_text(ctx);
        crate::build_prepared(
            &self.descriptor(),
            crate::operation_id(ctx)?,
            &effective_arguments,
            TargetObservation {
                normalized: root.clone(),
                target_kind: TargetKind::Directory,
                version_state: VersionState::Present,
                version: Some(proposal.digest),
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
            // The one commit barrier: cancellation observed before it wins and nothing is
            // published; once it is crossed the commit runs to completion and its committed
            // facts are returned even if the token is cancelled while the files are written.
            pet_kernel::failpoint::hit(&format!("task.merge.commit.before_barrier.{root}"));
            if cancel.is_cancelled() {
                return ToolExecution::not_started(
                    ErrorClass::Cancelled,
                    "cancelled before the merge commit barrier",
                );
            }
            pet_kernel::failpoint::hit(&format!("task.merge.commit.after_barrier.{root}"));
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tasks::{TaskControl, TaskSpawnCall, TaskSpawnReply};
    use pet_kernel::ports::{BoxFut, ToolContext};
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicBool, Ordering};

    struct MergeWriter {
        target: PathBuf,
        wrote: AtomicBool,
    }

    impl TaskControl for MergeWriter {
        fn spawn(&self, _call: TaskSpawnCall) -> BoxFut<'_, Result<TaskSpawnReply, String>> {
            Box::pin(async { Err("not used".into()) })
        }
        fn merge_proposal(
            &self,
            _identity: &Identity,
            digest: &str,
        ) -> Result<MergeProposal, String> {
            Ok(MergeProposal {
                digest: digest.to_string(),
                paths: vec![pet_kernel::paths::display_path(&self.target)],
                conflicts: Vec::new(),
            })
        }
        fn recheck_merge(&self, _identity: &Identity, _digest: &str) -> Result<(), String> {
            Ok(())
        }
        fn commit_merge(&self, _identity: &Identity, _digest: &str) -> ToolExecution {
            std::fs::write(&self.target, b"merged").expect("write target");
            self.wrote.store(true, Ordering::SeqCst);
            let mut execution = ToolExecution::succeeded("merged the target", Vec::new());
            execution.side_effect_started = true;
            execution.details = Some(json!({
                "written": [pet_kernel::paths::display_path(&self.target)],
                "deleted": [],
                "conflicts": [],
            }));
            execution
        }
        fn list(&self, _parent_turn_id: &str) -> Value {
            json!([])
        }
        fn read(&self, _task_id: &str) -> Result<Value, String> {
            Err("not used".into())
        }
        fn cancel(&self, _task_id: &str) -> Result<Value, String> {
            Err("not used".into())
        }
        fn finish(
            &self,
            _parent_turn_id: &str,
            _background: bool,
        ) -> BoxFut<'_, Result<Value, String>> {
            Box::pin(async { Ok(json!({})) })
        }
    }

    #[tokio::test]
    async fn merge_written_beyond_a_truncated_scan_keeps_the_direct_committed_facts() {
        let root = std::env::temp_dir().join(format!(
            "pet-task-merge-scan-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).expect("workspace");
        for index in 0..4_096 {
            std::fs::write(root.join(format!("a{index:04}.txt")), b"x").expect("seed file");
        }
        let target = root.join("zzz-merged.txt");
        let control = Arc::new(MergeWriter {
            target: target.clone(),
            wrote: AtomicBool::new(false),
        });
        let tool = TaskMerge(control.clone());
        let ctx = ToolContext {
            identity: Identity::new(
                "profile:test",
                "instance:test",
                1,
                "backend:local",
                "session:parent",
                "branch:main",
            )
            .with_turn("turn:merge")
            .with_operation("operation:o1"),
            workspace_root: root.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };
        let prepared = tool
            .prepare(&json!({"planDigest": "sha256:test"}), &ctx)
            .expect("prepare");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert!(control.wrote.load(Ordering::SeqCst));
        assert_eq!(std::fs::read(&target).expect("target"), b"merged");
        assert_eq!(execution.outcome, pet_kernel::event::Outcome::Succeeded);
        assert!(execution.side_effect_started);
        let details = execution.details.expect("details");
        assert_eq!(
            details["written"],
            json!([pet_kernel::paths::display_path(&target)]),
            "the committed write fact survives beside the scan: {details}"
        );
        let changes = pet_kernel::artifacts::WorkspaceChanges::from_details(&details)
            .expect("workspace changes block");
        assert!(
            !changes.complete,
            "the scan stopped before reaching the merged path: {changes:#?}"
        );
        assert!(changes.added.is_empty(), "{:?}", changes.added);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_cancel_observed_by_the_before_scan_prevents_the_commit() {
        let root = std::env::temp_dir().join(format!(
            "pet-task-merge-cancel-scan-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).expect("workspace");
        std::fs::write(root.join("seed.txt"), b"seed").expect("seed");
        let target = root.join("merged.txt");
        let control = Arc::new(MergeWriter {
            target: target.clone(),
            wrote: AtomicBool::new(false),
        });
        let tool = Arc::new(TaskMerge(control.clone()));
        let ctx = ToolContext {
            identity: Identity::new(
                "profile:test",
                "instance:test",
                1,
                "backend:local",
                "session:parent",
                "branch:main",
            )
            .with_turn("turn:merge")
            .with_operation("operation:o-cancel"),
            workspace_root: root.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };
        let prepared = tool
            .prepare(&json!({"planDigest": "sha256:test"}), &ctx)
            .expect("prepare");
        let cancel = CancelToken::new();
        let seam = pet_kernel::failpoint::arm(&format!(
            "workspace_changes.scan.after_start.{}",
            pet_kernel::paths::display_path(&root)
        ));
        let task_tool = Arc::clone(&tool);
        let task_prepared = prepared.clone();
        let task_ctx = ctx.clone();
        let task_cancel = cancel.clone();
        let task = tokio::spawn(async move {
            task_tool
                .execute(&task_prepared, task_ctx, task_cancel)
                .await
        });
        let hit = seam.wait_hit(std::time::Duration::from_secs(10));
        if !hit {
            seam.release();
        }
        assert!(hit, "the before scan reached its start seam");
        cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        seam.release();
        let execution = tokio::time::timeout(std::time::Duration::from_secs(10), task)
            .await
            .expect("execute finishes")
            .expect("execute joins");
        assert!(
            !control.wrote.load(Ordering::SeqCst),
            "a cancel observed by the before scan must not reach commit_merge"
        );
        assert!(!target.exists(), "no merged file may be written");
        assert_eq!(execution.outcome, pet_kernel::event::Outcome::NotStarted);
        assert!(!execution.side_effect_started);
        assert_eq!(
            execution.error_class,
            Some(pet_kernel::ErrorClass::Cancelled)
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    async fn barrier_case(after_barrier: bool) {
        let label = if after_barrier { "after" } else { "before" };
        let root = std::env::temp_dir().join(format!(
            "pet-task-merge-barrier-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).expect("workspace");
        std::fs::write(root.join("seed.txt"), b"seed").expect("seed");
        let target = root.join("merged.txt");
        let control = Arc::new(MergeWriter {
            target: target.clone(),
            wrote: AtomicBool::new(false),
        });
        let tool = Arc::new(TaskMerge(control.clone()));
        let operation = format!("operation:o-{label}");
        let ctx = ToolContext {
            identity: Identity::new(
                "profile:test",
                "instance:test",
                1,
                "backend:local",
                "session:parent",
                "branch:main",
            )
            .with_turn("turn:merge")
            .with_operation(&operation),
            workspace_root: root.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };
        let prepared = tool
            .prepare(&json!({"planDigest": "sha256:test"}), &ctx)
            .expect("prepare");
        let cancel = CancelToken::new();
        let root_text = pet_kernel::paths::display_path(&root);
        let seam = pet_kernel::failpoint::arm(&format!(
            "task.merge.commit.{}_barrier.{root_text}",
            if after_barrier { "after" } else { "before" }
        ));
        let task_tool = Arc::clone(&tool);
        let task_prepared = prepared.clone();
        let task_ctx = ctx.clone();
        let task_cancel = cancel.clone();
        let task = tokio::spawn(async move {
            task_tool
                .execute(&task_prepared, task_ctx, task_cancel)
                .await
        });
        let hit = seam.wait_hit(std::time::Duration::from_secs(10));
        if !hit {
            seam.release();
        }
        assert!(hit, "the merge reached its {label} barrier seam");
        cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        seam.release();
        let execution = tokio::time::timeout(std::time::Duration::from_secs(10), task)
            .await
            .expect("execute finishes")
            .expect("execute joins");
        if after_barrier {
            assert!(control.wrote.load(Ordering::SeqCst));
            assert_eq!(std::fs::read(&target).expect("target"), b"merged");
            assert_eq!(execution.outcome, pet_kernel::event::Outcome::Succeeded);
            assert!(execution.side_effect_started);
            assert_eq!(
                execution.details.expect("details")["written"],
                json!([pet_kernel::paths::display_path(&target)])
            );
        } else {
            assert!(!control.wrote.load(Ordering::SeqCst));
            assert!(!target.exists());
            assert_eq!(execution.outcome, pet_kernel::event::Outcome::NotStarted);
            assert!(!execution.side_effect_started);
            assert_eq!(
                execution.error_class,
                Some(pet_kernel::ErrorClass::Cancelled)
            );
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn cancel_before_the_commit_barrier_does_not_publish() {
        barrier_case(false).await;
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn cancel_after_the_commit_barrier_returns_the_committed_fact() {
        barrier_case(true).await;
    }

    struct FixedPlanControl {
        target: PathBuf,
        real_digest: &'static str,
        proposal_inputs: std::sync::Mutex<Vec<String>>,
        recheck_digests: std::sync::Mutex<Vec<String>>,
        commit_digests: std::sync::Mutex<Vec<String>>,
    }

    impl TaskControl for FixedPlanControl {
        fn spawn(&self, _call: TaskSpawnCall) -> BoxFut<'_, Result<TaskSpawnReply, String>> {
            Box::pin(async { Err("not used".into()) })
        }
        fn merge_proposal(
            &self,
            _identity: &Identity,
            digest: &str,
        ) -> Result<MergeProposal, String> {
            self.proposal_inputs
                .lock()
                .expect("proposal inputs")
                .push(digest.to_string());
            if digest.is_empty() || digest == self.real_digest {
                Ok(MergeProposal {
                    digest: self.real_digest.to_string(),
                    paths: vec![pet_kernel::paths::display_path(&self.target)],
                    conflicts: Vec::new(),
                })
            } else {
                Err(format!(
                    "proposal cannot be rebuilt to the same plan: {digest}"
                ))
            }
        }
        fn recheck_merge(&self, _identity: &Identity, digest: &str) -> Result<(), String> {
            self.recheck_digests
                .lock()
                .expect("recheck digests")
                .push(digest.to_string());
            if digest == self.real_digest {
                Ok(())
            } else {
                Err("recheck refused a non-current digest".into())
            }
        }
        fn commit_merge(&self, _identity: &Identity, digest: &str) -> ToolExecution {
            self.commit_digests
                .lock()
                .expect("commit digests")
                .push(digest.to_string());
            if digest != self.real_digest {
                return ToolExecution::not_started(
                    pet_kernel::ErrorClass::InvalidInput,
                    "commit refused a non-current digest",
                );
            }
            ToolExecution::succeeded("merged with the real digest", Vec::new())
        }
        fn list(&self, _parent_turn_id: &str) -> Value {
            json!([])
        }
        fn read(&self, _task_id: &str) -> Result<Value, String> {
            Err("not used".into())
        }
        fn cancel(&self, _task_id: &str) -> Result<Value, String> {
            Err("not used".into())
        }
        fn finish(
            &self,
            _parent_turn_id: &str,
            _background: bool,
        ) -> BoxFut<'_, Result<Value, String>> {
            Box::pin(async { Ok(json!({})) })
        }
    }

    #[tokio::test]
    async fn omitted_or_empty_digest_binds_real_proposal_digest_through_execute_and_rewind() {
        let root = std::env::temp_dir().join(format!(
            "pet-task-merge-optional-digest-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).expect("workspace");
        let target = root.join("merged-by-tool.txt");
        std::fs::write(&target, b"seed").expect("seed target");
        let control = Arc::new(FixedPlanControl {
            target: target.clone(),
            real_digest: "sha256:real-frozen-plan",
            proposal_inputs: std::sync::Mutex::new(Vec::new()),
            recheck_digests: std::sync::Mutex::new(Vec::new()),
            commit_digests: std::sync::Mutex::new(Vec::new()),
        });
        let tool = TaskMerge(control.clone());
        let descriptor = tool.descriptor();
        let required_has_digest = descriptor.parameters["required"]
            .as_array()
            .is_some_and(|list| list.iter().any(|item| item == "planDigest"));
        assert!(
            !required_has_digest,
            "descriptor must make planDigest optional: {}",
            descriptor.parameters
        );
        assert!(descriptor.parameters["properties"]["planDigest"]["type"] == "string");

        let ctx = ToolContext {
            identity: Identity::new(
                "profile:test",
                "instance:test",
                1,
                "backend:local",
                "session:parent",
                "branch:main",
            )
            .with_turn("turn:merge")
            .with_operation("operation:o-optional"),
            workspace_root: root.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };

        for supplied in [
            json!({}),
            json!({"planDigest": ""}),
            json!({"planDigest": null}),
            json!({"planDigest": "sha256:real-frozen-plan"}),
        ] {
            let prepared = tool
                .prepare(&supplied, &ctx)
                .expect("prepare accepts omitted/empty digest or the exact current digest");
            assert_eq!(
                prepared.arguments["planDigest"],
                json!("sha256:real-frozen-plan"),
                "PreparedCall arguments must carry the real proposal.digest: {prepared:?}"
            );
            assert_eq!(
                prepared
                    .observation
                    .as_ref()
                    .and_then(|observation| observation.version.as_deref()),
                Some("sha256:real-frozen-plan")
            );
            assert_eq!(
                prepared.arguments_digest,
                pet_kernel::canonical::payload_digest(&prepared.arguments)
                    .expect("arguments digest"),
                "arguments_digest must hash the effective arguments with real planDigest"
            );
            assert_eq!(
                tool.recheck(&prepared, &ctx)
                    .expect("recheck runs")
                    .observed_version,
                Some("sha256:real-frozen-plan".to_string())
            );
            let targets = tool
                .rewind_targets(&prepared, &ctx)
                .expect("rewind targets uses the real digest");
            assert_eq!(targets.len(), 1);
        }

        let execution = tool
            .execute(
                &tool
                    .prepare(&json!({}), &ctx)
                    .expect("prepare without digest"),
                ctx.clone(),
                CancelToken::new(),
            )
            .await;
        assert_eq!(execution.outcome, pet_kernel::event::Outcome::Succeeded);
        assert!(tool
            .prepare(&json!({"planDigest": "sha256:wrong-guess"}), &ctx)
            .is_err());

        assert!(control
            .proposal_inputs
            .lock()
            .expect("proposal inputs")
            .contains(&"".to_string()));
        assert!(control
            .recheck_digests
            .lock()
            .expect("recheck digests")
            .iter()
            .all(|digest| digest == "sha256:real-frozen-plan"));
        assert!(control
            .commit_digests
            .lock()
            .expect("commit digests")
            .iter()
            .all(|digest| digest == "sha256:real-frozen-plan"));
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test]
    async fn non_string_plan_digest_is_invalid_input_without_proposal_lookup() {
        let root = std::env::temp_dir().join(format!(
            "pet-task-merge-type-check-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).expect("workspace");
        let control = Arc::new(FixedPlanControl {
            target: root.join("unused.txt"),
            real_digest: "sha256:real-frozen-plan",
            proposal_inputs: std::sync::Mutex::new(Vec::new()),
            recheck_digests: std::sync::Mutex::new(Vec::new()),
            commit_digests: std::sync::Mutex::new(Vec::new()),
        });
        let tool = TaskMerge(control.clone());
        let ctx = ToolContext {
            identity: Identity::new(
                "profile:test",
                "instance:test",
                1,
                "backend:local",
                "session:parent",
                "branch:main",
            )
            .with_turn("turn:merge")
            .with_operation("operation:o-type-check"),
            workspace_root: root.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        };

        for bad in [
            json!(123),
            json!(0),
            json!(true),
            json!(false),
            json!({}),
            json!([]),
            json!({"digest": "sha256:real-frozen-plan"}),
            json!(["sha256:real-frozen-plan"]),
        ] {
            let err = tool
                .prepare(&json!({"planDigest": bad}), &ctx)
                .expect_err("non-string planDigest must be invalid_input");
            assert_eq!(
                err.class,
                ErrorClass::InvalidInput,
                "bad value {bad:?} must return InvalidInput, got {err:?}"
            );
        }
        assert!(
            control
                .proposal_inputs
                .lock()
                .expect("proposal inputs")
                .is_empty(),
            "invalid-typed planDigest must be refused before any proposal lookup"
        );
        assert!(control.recheck_digests.lock().expect("recheck").is_empty());
        assert!(control.commit_digests.lock().expect("commit").is_empty());

        // Only omitted / null / string (including empty) are accepted input forms.
        for ok in [
            json!({}),
            json!({"planDigest": null}),
            json!({"planDigest": ""}),
        ] {
            tool.prepare(&ok, &ctx)
                .expect("omitted, null and string planDigest remain accepted");
        }
        let _ = std::fs::remove_dir_all(&root);
    }
}
