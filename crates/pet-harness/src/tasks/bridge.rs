//! The `pet-tools` port, implemented over the service.
//!
//! `pet-tools` owns the four tool descriptors and the parsing of the model's call; it cannot own
//! the lifecycle, because the lifecycle needs the store, the loop and the provider — which is
//! `pet-harness`. This file is the seam: it turns a [`pet_tools::tasks::TaskSpawnCall`] into the
//! service's own request (one conversion, so the two spellings cannot drift), and turns the
//! service's answers into JSON the model reads.
//!
//! What the seam deliberately does **not** do: invent a parent, widen a scope, or answer "the
//! child is done" before the service said so.

use std::path::PathBuf;
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::ports::BoxFut;
use pet_tools::tasks::{
    BatchItemReply, BatchReply, TaskBatchCall, TaskControl, TaskReadRequest, TaskResumeCall,
    TaskResumeReply, TaskSendCall, TaskSendReply, TaskSpawnCall, TaskSpawnReply,
};

use crate::tasks::model::{
    BatchItemRequest, BatchRequest, ChildBrief, SpawnRequest, TaskBudget, WorkspaceMode,
};
use crate::tasks::service::{ParentFinish, ParentScope, TaskService};

/// What the bridge needs on top of the service. Refreshed whenever the parent's runner is
/// rebuilt, so a child never inherits a policy the user has already narrowed.
#[derive(Clone, Debug, Default)]
pub struct TaskWiring {
    /// The roots a parent may hand to a child (`PolicyConfig::parent_scope_roots`). Empty means
    /// the workspace itself and nothing else — a child can only narrow, never widen.
    pub parent_scope_roots: Vec<String>,
}

/// The port implementation.
pub struct TaskControlBridge {
    service: Arc<TaskService>,
    wiring: TaskWiring,
}

impl TaskControlBridge {
    pub fn new(service: Arc<TaskService>, wiring: TaskWiring) -> TaskControlBridge {
        TaskControlBridge { service, wiring }
    }

    fn scope(&self, call: &TaskSpawnCall) -> Result<ParentScope, String> {
        let pool = self
            .service
            .pool(&call.parent_turn_id)
            .ok_or_else(|| "the parent has no active request ledger".to_owned())?;
        let request_bound = pool.lock().expect("budget pool").bound();
        Ok(ParentScope {
            parent_turn_id: call.parent_turn_id.clone(),
            parent_session_id: call.parent_session_id.clone(),
            depth: 0,
            workspace_root: PathBuf::from(&call.workspace_root),
            parent_scope_roots: self.wiring.parent_scope_roots.clone(),
            request_bound,
        })
    }
}

/// What the model asked to spend, as the service's own type. One conversion, so the two
/// spellings cannot drift: `None` on either time field means "the service's default applies".
fn budget_of(call: &TaskSpawnCall) -> TaskBudget {
    let mut budget = TaskBudget::requests(call.model_requests);
    if let Some(wall_clock_ms) = call.wall_clock_ms {
        budget = budget.with_wall_clock_ms(wall_clock_ms);
    }
    if let Some(tool_seconds) = call.tool_seconds {
        budget = budget.with_tool_seconds(tool_seconds);
    }
    budget
}

impl TaskControl for TaskControlBridge {
    fn spawn(&self, call: TaskSpawnCall) -> BoxFut<'_, Result<TaskSpawnReply, String>> {
        Box::pin(async move {
            let request = SpawnRequest {
                task: call.task.clone(),
                workspace_mode: WorkspaceMode::parse(&call.workspace_mode)
                    .unwrap_or(WorkspaceMode::ReadOnly),
                allowed_paths: call.allowed_paths.clone(),
                budget: budget_of(&call),
                deadline_ms: call.deadline_ms,
                role_id: call.role_id.clone(),
                detach: call.detach,
                origin: super::model::TaskOrigin::ModelTaskSpawn,
            };
            match self.service.spawn(&self.scope(&call)?, request).await {
                Ok(receipt) => Ok(TaskSpawnReply {
                    task_id: receipt.task_id,
                    status: receipt.status,
                    child_session_id: receipt.child_session_id,
                    granted_requests: receipt.granted_requests,
                    wall_clock_ms: receipt.wall_clock_ms,
                    tool_time_ms: receipt.tool_time_ms,
                    role_id: receipt.role_id,
                }),
                // The reason travels as text because that is what the model reads. It is never
                // dropped: "refused" without "why" is the answer that makes a model retry blindly.
                Err(error) => Err(error.to_string()),
            }
        })
    }

    fn spawn_batch(&self, call: TaskBatchCall) -> BoxFut<'_, Result<BatchReply, String>> {
        Box::pin(async move {
            // Every item came from one call, so they share one parent scope; the first item's
            // call carries it. An empty batch cannot get here (the tool refuses fewer than two),
            // but a caller that builds one by hand gets a refusal instead of a panic.
            let Some(first) = call.items.first() else {
                return Err("a batch needs at least two jobs".to_string());
            };
            let scope = self.scope(&first.call)?;
            let shared = ChildBrief {
                goal: call.shared.goal.clone(),
                constraints: call.shared.constraints.clone(),
                acceptance: call.shared.acceptance.clone(),
            };
            let items: Vec<BatchItemRequest> = call
                .items
                .iter()
                .map(|item| BatchItemRequest {
                    request: SpawnRequest {
                        task: item.call.task.clone(),
                        workspace_mode: WorkspaceMode::parse(&item.call.workspace_mode)
                            .unwrap_or(WorkspaceMode::ReadOnly),
                        allowed_paths: item.call.allowed_paths.clone(),
                        budget: budget_of(&item.call),
                        deadline_ms: item.call.deadline_ms,
                        role_id: item.call.role_id.clone(),
                        detach: item.call.detach,
                        origin: super::model::TaskOrigin::ModelTaskSpawn,
                    },
                    // The narrowing an item adds: extra constraints/acceptance, never a goal.
                    brief: ChildBrief {
                        goal: String::new(),
                        constraints: item.constraints.clone(),
                        acceptance: item.acceptance.clone(),
                    },
                })
                .collect();
            let outcome = self
                .service
                .spawn_batch(&scope, BatchRequest { shared, items })
                .await;
            Ok(BatchReply {
                refusal: outcome.refusal,
                items: outcome
                    .items
                    .into_iter()
                    .map(|item| BatchItemReply {
                        index: item.index,
                        role_id: item.role_id,
                        task_id: item.task_id,
                        started: item.started,
                        queued: item.queued,
                        error: item.error,
                    })
                    .collect(),
            })
        })
    }

    fn prepare_merge<'a>(
        &'a self,
        identity: &'a pet_kernel::Identity,
    ) -> BoxFut<'a, Result<pet_tools::tasks::MergeReadiness, String>> {
        Box::pin(async move {
            // One translation from the service's own three-way answer, so the tool layer
            // cannot grow a second interpretation of "pending" or "changed".
            Ok(match self.service.merge_readiness(identity)? {
                crate::tasks::service::MergeReadiness::Ready(plan) => {
                    pet_tools::tasks::MergeReadiness::Ready(plan)
                }
                crate::tasks::service::MergeReadiness::Pending { running } => {
                    pet_tools::tasks::MergeReadiness::Pending { running }
                }
                crate::tasks::service::MergeReadiness::Changed {
                    task_id,
                    result_revision,
                } => pet_tools::tasks::MergeReadiness::Changed {
                    task_id,
                    result_revision,
                },
            })
        })
    }
    fn merge_proposal(
        &self,
        identity: &pet_kernel::Identity,
        digest: &str,
    ) -> Result<pet_tools::task_merge::MergeProposal, String> {
        self.service.merge_proposal(identity, digest)
    }
    fn recheck_merge(&self, identity: &pet_kernel::Identity, digest: &str) -> Result<(), String> {
        self.service.recheck_merge(identity, digest)
    }
    fn commit_merge(
        &self,
        identity: &pet_kernel::Identity,
        digest: &str,
    ) -> pet_kernel::ports::ToolExecution {
        self.service.commit_merge(identity, digest)
    }

    fn resume(&self, call: TaskResumeCall) -> BoxFut<'_, Result<TaskResumeReply, String>> {
        Box::pin(async move {
            match self
                .service
                .resume_child(
                    &call.parent_turn_id,
                    &call.parent_session_id,
                    &call.task_id,
                    &call.prompt,
                )
                .await
            {
                Ok(receipt) => Ok(TaskResumeReply {
                    queued: receipt.status == "queued",
                    task_id: receipt.task_id,
                    status: receipt.status,
                    child_session_id: receipt.child_session_id,
                }),
                // The reason travels as text: "refused" without "why" makes a model retry blindly.
                Err(error) => Err(error.to_string()),
            }
        })
    }

    fn send(&self, call: TaskSendCall) -> BoxFut<'_, Result<TaskSendReply, String>> {
        Box::pin(async move { self.service.send_guidance(&call) })
    }

    fn auto_roles(&self) -> bool {
        self.service.fish_school_enabled()
    }

    fn list(&self, parent_turn_id: &str) -> Value {
        let mut tree = self.service.tree(parent_turn_id);
        if let Some(store) = self.service.store_ref() {
            let scope = match store.turn(parent_turn_id) {
                Ok(Some(turn)) => Ok((turn.session_id, turn.branch_id)),
                Ok(None) => Err(format!(
                    "the parent turn `{parent_turn_id}` has no recorded route, so child results \
                     cannot be checked against the current branch"
                )),
                Err(error) => Err(format!("the parent turn route could not be read: {error}")),
            };
            match scope {
                Ok((session_id, branch_id)) => {
                    if let Err(error) =
                        super::stored::align_tree_results(store, &session_id, &branch_id, &mut tree)
                    {
                        super::stored::mark_tree_read_failed(
                            &mut tree,
                            format!("the branch's visible task results could not be read: {error}"),
                        );
                    }
                }
                Err(reason) => super::stored::mark_tree_read_failed(&mut tree, reason),
            }
        }
        tree
    }

    fn read(&self, task_id: &str) -> Result<Value, String> {
        // The execution-time snapshot is attached to **both** answers below: a settled child
        // and a running one are the same task, and a reader that learned the role while it ran
        // must not lose it the moment it settles.
        let identity = self.service.identity_of(task_id).unwrap_or_default();
        let child = self.service.child(task_id).ok_or_else(|| {
            format!("there is no task `{task_id}`; task.list shows the ids this turn created")
        })?;
        let mut view = match child.result {
            Some(result) => result.to_view(),
            None => json!({
                "taskId": child.task_id,
                "parentTurnId": child.parent_turn_id,
                "childSessionId": child.child_session_id,
                "status": child.phase.as_str(),
                "summary": "this child has not settled yet; its result is folded in \
                            when it finishes",
                "reservedRequests": child.reserved_requests,
            }),
        };
        view["role"] = identity.role_view();
        view["identity"] = identity.identity_view();
        view["origin"] = serde_json::json!(self
            .service
            .origin_of(task_id)
            .unwrap_or(super::model::TaskOrigin::Unknown)
            .as_str());
        super::usage::attach_usage(
            self.service.store_ref(),
            child.phase == super::model::ChildPhase::Settled,
            &mut view,
        );
        Ok(view)
    }

    fn read_in_scope(
        &self,
        request: &TaskReadRequest,
        identity: &pet_kernel::Identity,
    ) -> Result<Value, String> {
        self.service.read_in_scope(request, identity)
    }

    fn cancel(&self, task_id: &str) -> Result<Value, String> {
        let existed = self.service.child(task_id).is_some();
        if !existed {
            return Err(format!("there is no task `{task_id}`"));
        }
        let requested = self.service.cancel(task_id);
        Ok(json!({
            "taskId": task_id,
            "cancelRequested": requested,
            // Stated plainly: a request is not a stop. The child's own cancel scope and the
            // process tree behind it have to prove they are quiet, which `task.list` shows as a
            // terminal phase.
            "stopped": false,
            "note": "cancellation was requested; the child is stopped when its phase is \
                     settled/unknown and its result is folded in",
        }))
    }

    fn finish(&self, parent_turn_id: &str, background: bool) -> BoxFut<'_, Result<Value, String>> {
        // Owned before the future exists: `BoxFut<'_>` is tied to `&self`, and a borrow of the
        // caller's string would have to outlive the box.
        let parent = parent_turn_id.to_string();
        Box::pin(async move {
            let finish = if background {
                ParentFinish::BackgroundGoal {
                    authorized_by_user: true,
                }
            } else {
                ParentFinish::CancelRemaining
            };
            match self.service.finish_parent(&parent, finish).await {
                Ok(report) => Ok(json!({
                    "cancelled": report.cancelled,
                    "continued": report.continued,
                    "releasedRequests": report.released_requests,
                    "quiescent": report.quiescent,
                })),
                Err(error) => Err(error.to_string()),
            }
        })
    }
}
