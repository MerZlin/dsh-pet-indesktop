use std::path::Path;
use std::sync::Arc;

use pet_store::Store;
use pet_tools::tasks::TaskControl;

struct SchedulePort(pet_rpc::server::schedule_host::ScheduleHost);

impl pet_tools::schedule::SchedulePort for SchedulePort {
    fn request<'a>(
        &'a self,
        identity: pet_kernel::Identity,
        verb: &'static str,
        arguments: &'a serde_json::Value,
        cancel: pet_kernel::CancelToken,
    ) -> pet_kernel::BoxFut<'a, serde_json::Value> {
        Box::pin(self.0.request(identity, verb, arguments, cancel))
    }
}

use crate::{output_blob, HarnessConfig, StoreRetentionLog};

#[path = "tool_registry.rs"]
mod tool_registry;

/// The identities a memory write may be filed under, as one argument.
///
/// Bundled rather than passed as two `&str`s: `tools_for` already carries the store, the
/// workspace, two switches, the MCP table and the task service, and a fifth positional
/// string is the point where "which one was persona?" becomes a real question.
#[derive(Clone, Copy)]
pub(crate) struct MemoryIdentity<'a> {
    pub(crate) workspace_id: &'a str,
    pub(crate) persona_id: Option<&'a str>,
}

/// What a tool table needs from this process besides the workspace itself.
pub(crate) struct HostPorts<'a> {
    pub(crate) memory: MemoryIdentity<'a>,
    pub(crate) tasks: Option<Arc<dyn pet_tools::tasks::TaskControl>>,
    pub(crate) background: Arc<pet_tools::background::BackgroundProcesses>,
    /// Whether this table also offers `goal.create`/`goal.update`. A goal turn offers
    /// `task.*` but not another goal, so the two capabilities cannot share one switch.
    pub(crate) offer_goals: bool,
}

/// The memory write port, over the same service the RPC surface uses.
///
/// The scope identity is bound here, not by the tool: the user profile is the store's own id,
/// the workspace id is the one this process was told, the persona id is the character slot.
/// The proposal carries `origin: extracted` because that is what it is — a model's suggestion,
/// not the user's own act — which is why a proposal aimed at the shared profile is refused by
/// the store's gate and reported as "the user has to confirm it" instead of being saved.
struct HarnessMemoryPropose {
    store: Store,
    workspace_id: String,
    persona_id: Option<String>,
}

impl pet_tools::MemoryPropose for HarnessMemoryPropose {
    fn propose(
        &self,
        ctx: &pet_kernel::ports::ToolContext,
        proposal: &pet_tools::MemoryProposal,
    ) -> Result<pet_tools::MemoryProposalOutcome, String> {
        use pet_store::memory::{
            MemoryDraft, MemoryMutation, MemoryMutationOutcome, MemoryOperation,
        };
        let scope = proposal.scope.as_str();
        let scope_id = match scope {
            "user" => self.store.profile_id().to_string(),
            "workspace" => {
                if self.workspace_id.trim().is_empty() {
                    return Ok(pet_tools::MemoryProposalOutcome::Refused {
                        reason: "scope_not_owned".to_string(),
                        detail: "this process was not told a workspace id, so a workspace fact \
                                 has nowhere to live"
                            .to_string(),
                    });
                }
                self.workspace_id.clone()
            }
            "persona" => match self.persona_id.clone() {
                Some(persona) if !persona.trim().is_empty() => persona,
                _ => {
                    return Ok(pet_tools::MemoryProposalOutcome::Refused {
                        reason: "scope_not_owned".to_string(),
                        detail: "this process is not running for a character, so a persona fact \
                                 has nowhere to live"
                            .to_string(),
                    });
                }
            },
            "session" => ctx.identity.session_id.clone(),
            other => {
                return Ok(pet_tools::MemoryProposalOutcome::Refused {
                    reason: "scope_not_owned".to_string(),
                    detail: format!("unknown scope {other}"),
                });
            }
        };
        let parsed_scope = pet_store::memory::MemoryScope::parse(scope).ok_or_else(|| {
            format!("the store does not know the scope {scope}, so nothing was written")
        })?;
        let kind = pet_kernel::memory::MemoryKind::parse(&proposal.kind)
            .ok_or_else(|| format!("the store does not know the kind {}", proposal.kind))?;
        let draft = MemoryDraft {
            scope: parsed_scope,
            scope_id,
            kind,
            text: proposal.text.clone(),
            // A model's proposal is an extraction. The store refuses an extraction aimed at the
            // shared user profile, which is exactly the check that keeps "the user once said"
            // from becoming "the user is".
            origin: pet_kernel::memory::MemoryOrigin::Extracted,
            source_refs: vec![pet_store::memory::SourceRef {
                engine: "harness".to_string(),
                session_id: Some(ctx.identity.session_id.clone()),
                turn_id: ctx.identity.turn_id.clone(),
                event_id: None,
                file_id: None,
                source_digest: None,
                observed_at: Some(pet_kernel::time::now_rfc3339_millis()),
            }],
            subject_key: None,
            predicate_key: None,
            valid_from: None,
            valid_until: None,
            pinned: false,
            observed_at: Some(pet_kernel::time::now_rfc3339_millis()),
            source_digest: None,
            source_path: None,
        };
        let outcome = self
            .store
            .memory_mutate(MemoryMutation {
                mutation_id: format!(
                    "mutation:{}-{}",
                    ctx.identity
                        .operation_id
                        .clone()
                        .unwrap_or_else(|| "unknown".to_string()),
                    ctx.identity
                        .turn_id
                        .clone()
                        .unwrap_or_else(|| "turn".to_string())
                ),
                user_profile_id: self.store.profile_id().to_string(),
                expected_revision: None,
                operation: MemoryOperation::Add,
                draft: Some(draft),
            })
            .map_err(|error| error.to_string())?;
        Ok(match outcome {
            MemoryMutationOutcome::Applied(entry) => pet_tools::MemoryProposalOutcome::Stored {
                entry_id: entry.id,
                scope: entry.scope.as_str().to_string(),
                kind: entry.kind.as_str().to_string(),
                revision: entry.revision,
            },
            MemoryMutationOutcome::Merged {
                entry,
                added_source,
            } => pet_tools::MemoryProposalOutcome::Merged {
                entry_id: entry.id,
                scope: entry.scope.as_str().to_string(),
                revision: entry.revision,
                added_source,
            },
            MemoryMutationOutcome::Replayed { entry } => pet_tools::MemoryProposalOutcome::Merged {
                entry_id: entry.id,
                scope: entry.scope.as_str().to_string(),
                revision: entry.revision,
                added_source: false,
            },
            MemoryMutationOutcome::Conflict { .. } => pet_tools::MemoryProposalOutcome::Refused {
                reason: "conflict".to_string(),
                detail: "the entry moved while this was being written".to_string(),
            },
            MemoryMutationOutcome::Refused { reason, detail } => {
                pet_tools::MemoryProposalOutcome::Refused {
                    reason: reason.as_str().to_string(),
                    detail,
                }
            }
        })
    }
}

pub(crate) struct ToolTable {
    /// The task declarations stay registered when disabled so the policy can explain their
    /// absence from offeredTools, using the same hard guard that refuses dispatch.
    task_control: Arc<dyn TaskControl>,
}

impl ToolTable {
    pub(crate) fn register_schedule(
        runner: &mut pet_loop::TurnRunner,
        host: pet_rpc::server::schedule_host::ScheduleHost,
    ) {
        pet_tools::schedule::register(
            runner.tools_mut(),
            Arc::new(SchedulePort(host)),
            pet_rpc::server::schedule_host::TIMEOUT_MS + 1_000,
        );
    }

    pub(crate) fn new(tasks: &Arc<crate::tasks::TaskService>, config: &HarnessConfig) -> Self {
        let task_control = Arc::new(crate::tasks::TaskControlBridge::new(
            Arc::clone(tasks),
            Self::task_wiring(config),
        ));
        Self { task_control }
    }

    pub(crate) fn task_control(&self) -> Option<Arc<dyn TaskControl>> {
        Some(Arc::clone(&self.task_control))
    }

    /// The tool table a turn is offered, built from the store this harness owns.
    ///
    /// One place, so the two construction sites (open and every rebuild) cannot drift: a
    /// registry without `recall` is a tool table where the compaction summary names a log
    /// nothing can read.
    ///
    /// `test_tools` is the operator's explicit ask for the probe `pet-tools` keeps out of
    /// the production set (H0-B14/F15) — it comes from `--test-tools` and from nothing
    /// else, so a production process cannot pick it up from its environment.
    pub(crate) fn tools_for(
        store: &Store,
        workspace: &Path,
        test_tools: bool,
        host_tools: Option<&str>,
        mcp: Option<&pet_tools::mcp::McpServers>,
        ports: HostPorts<'_>,
    ) -> pet_kernel::ports::ToolRegistry {
        let HostPorts {
            memory,
            tasks,
            background,
            offer_goals,
        } = ports;
        background.set_output_blob(Arc::new(output_blob::StoreOutputBlob(store.clone())));
        // The retain/stop decisions are durable records of the user's own acts; the registry
        // writes them through this port before it answers.
        background.set_retention_log(Arc::new(StoreRetentionLog::new(store.clone())));
        // Three capabilities need something only this process has: the log (`recall`), the
        // recorded skill decisions (`skill.update`), and the search backend the product
        // declared. Each is wired here once, so `open` and a rebuild cannot disagree about
        // what the tool table offers (X10/B10/B11).
        // Goal creation is independent of task delegation: a regular model turn may create
        // a goal even when child tasks are disabled. Continuations and child runners pass
        // `offer_goals: false`; the global tools switch withholds these declarations with
        // every other tool in the runtime capability projection.
        let wiring = pet_tools::HostWiring {
            recall: Some(crate::recall_source::StoreRecall::new(store.clone()).into_source()),
            skill_state: Some(
                crate::skills_source::StoreSkillState::new(store.clone()).into_state(),
            ),
            // W15-D4: the servers the host declared, as one shared instance. `None` (the
            // caller has no instance) registers no `mcp:` tool at all, which is the
            // byte-for-byte behaviour of the table before this lane.
            mcp: mcp.map(|servers| std::sync::Arc::new(servers.clone())),
            // The caller selects whether to offer task delegation; child and goal runners do not.
            tasks,
            background: Some(background),
            tools: pet_tools::HostTools::parse(host_tools),
            test_tools,
        };
        let mut registry = tool_registry::host_registry(workspace, wiring);
        if offer_goals {
            crate::goals::model_tools::register(&mut registry, store, memory.workspace_id, None);
        }
        // W16-D5B: `memory.remember` proposes a line, and the authority that decides is the
        // store this process already owns. The scope identity (profile, workspace, persona,
        // session) is bound here — the tool cannot name somebody else's — and the proposal
        // carries `origin: extracted`, so a line aimed at the shared user profile is refused
        // by the store's gate instead of becoming "a fact about the user".
        registry.register(std::sync::Arc::new(pet_tools::MemoryRemember::new(
            std::sync::Arc::new(HarnessMemoryPropose {
                store: store.clone(),
                workspace_id: memory.workspace_id.to_string(),
                persona_id: memory.persona_id.map(str::to_string),
            }) as std::sync::Arc<dyn pet_tools::MemoryPropose>,
        )));
        // W16-D5C: the read side of the same authority. A turn's context carries at most 24
        // lines / 4 KiB, and "N more remembered entries did not fit" used to be the end of the
        // road — `memory.remember` was the model's only memory verb while the store's
        // `memory.query` / `memory.read` were RPC verbs a client spoke. These two read the rows
        // the turn may see through the same store query the settings page uses, with the
        // workspace and the character bound here (never named by the model).
        let memory_read: std::sync::Arc<dyn pet_tools::MemoryReadSource> =
            std::sync::Arc::new(crate::memory_read::StoreMemoryRead::new(
                store.clone(),
                Some(memory.workspace_id),
                memory.persona_id,
            ));
        registry.register(std::sync::Arc::new(pet_tools::MemoryQueryTool::new(
            std::sync::Arc::clone(&memory_read),
        )));
        registry.register(std::sync::Arc::new(pet_tools::MemoryReadTool::new(
            memory_read,
        )));
        registry
    }

    /// The scope a parent may hand to a child: the roots the policy already allows. A child can
    /// only narrow this, and the service refuses a path outside it instead of trusting a prompt.
    fn task_wiring(config: &HarnessConfig) -> crate::tasks::TaskWiring {
        crate::tasks::TaskWiring {
            parent_scope_roots: config.policy.parent_scope_roots.clone(),
        }
    }
}
