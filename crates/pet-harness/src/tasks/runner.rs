//! The real child runner: a child is a **turn**, not a second loop.
//!
//! It reuses everything a turn already has — the same store, the same provider protocol, the same
//! tool table builder, the same verifier — and adds exactly two things a parent needs:
//!
//! * **A budgeted provider.** Each model dispatch claims one request from the shared pool under
//!   the child owner. Retries, redirects and summary requests use the same authority.
//! * **A tool table with no parent scheduling tools.** Depth one is structural: a child's registry
//!   is built by the same factory the parent used, with no task control attached, so a child has
//!   no tool for spawning or steering siblings even if the prompt asked for one; the runner injects
//!   only `task.respond` for the child's own run. (The service refuses depth ≥ 1 as well; two
//!   independent reasons are cheaper than one promise.)
//!
//! What is deliberately **not** here: an approval path of its own. The child inherits the parent's
//! execution tier through the policy, which is what the design says ("child 继承父的执行档，不新开
//! 授权路径"). A call that would need a human to answer is **delegated to the parent's own fanout**:
//! `Harness` wires `tasks::TaskRunnerParts.approvals` to `ChildApprovalBroker`
//! (`crates/pet-harness/src/lib.rs:1937-1996`), which rewrites the request identity to the parent
//! turn and hands it to the same `Fanout` the parent's own turns use — the user answers once, in
//! the parent's UI, and the child is told the same decision. Refusing is only the fallback: no live
//! parent turn, parent already settled or cancelled, or no fanout attached replies
//! `Deny / parent_approval_unavailable`. There is still no second place where approvals can be
//! granted — the child never answers itself.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Instant;

use pet_kernel::event::{TerminalState, Verdict};
use pet_kernel::ports::Tool;
use pet_kernel::ports::Verifier;
use pet_kernel::ports::{
    BoxFut, PreparedCall, Provider, ProviderError, ProviderErrorClass, ProviderOutcome,
    ProviderRequest, ProviderSink, RecheckOutcome, TargetObservation, ToolContext, ToolDescriptor,
    ToolError, ToolExecution, ToolRegistry,
};
use pet_kernel::{CancelToken, DedupKey, Identity, IntentKind};
use pet_loop::{ApprovalBroker, LoopConfig, TurnControl, TurnRequest, TurnRunner};
use pet_permission::{ExecTier, PolicyConfig};
use pet_store::Store;

use crate::async_inputs::ChildAsyncInputs;
use crate::task_messages::{ChildRespondPort, ChildResponseBinding};
use crate::tasks::budget::BudgetPool;
use crate::tasks::model::{
    ArtifactRef, ChildLimits, ResultKind, ToolClock, VerificationState, CANCEL_REASON_TOOL_TIME,
};
use crate::tasks::service::{ChildRunContext, ChildRunOutcome, ChildRunner, TaskService};

/// One child tool, charged against the child's tool-time allowance.
///
/// Two things happen on every call, and both are needed:
///
/// * the elapsed time is charged after the call, so the *next* call sees a smaller allowance;
/// * the call itself is bounded by the remaining allowance, because a tool that hangs never
///   comes back to be charged. Charging only afterwards would let the hung call run forever.
///
/// A call that is cut short is reported as `outcome_unknown`, not as a clean failure: the tool
/// *did* start, so "nothing happened" would be a claim nobody can back. The turn is cancelled
/// with [`CANCEL_REASON_TOOL_TIME`], which is how the service tells "a bound ran out" (a
/// failure the parent re-plans around) from "the user stopped it".
struct BudgetedTool {
    inner: Arc<dyn Tool>,
    clock: Arc<ToolClock>,
}

impl BudgetedTool {
    fn exhausted(
        &self,
        cancel: &CancelToken,
        tool: &str,
        started: bool,
    ) -> pet_kernel::ports::ToolExecution {
        self.clock.trip(tool);
        cancel.cancel(
            CANCEL_REASON_TOOL_TIME,
            &pet_kernel::time::now_rfc3339_millis(),
        );
        let mut execution = pet_kernel::ports::ToolExecution::not_started(
            pet_kernel::ErrorClass::Timeout,
            self.clock.limit_report(),
        );
        if started {
            execution.outcome = pet_kernel::event::Outcome::OutcomeUnknown;
            execution.side_effect_started = true;
            // Nobody proved this process tree stopped; the child's own cancellation is what
            // stops it, and the deadline is the outer bound if even that fails.
            execution.execution_quiescent = false;
        }
        execution
    }
}

impl Tool for BudgetedTool {
    fn descriptor(&self) -> pet_kernel::ports::ToolDescriptor {
        self.inner.descriptor()
    }

    fn before_delivery<'a>(
        &'a self,
        identity: &'a Identity,
    ) -> BoxFut<'a, Result<Option<pet_kernel::ports::ToolCallDraft>, String>> {
        self.inner.before_delivery(identity)
    }

    fn on_turn_end<'a>(&'a self, identity: &'a Identity) -> BoxFut<'a, Vec<String>> {
        self.inner.on_turn_end(identity)
    }

    fn auxiliary_targets(
        &self,
        prepared: &pet_kernel::ports::PreparedCall,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<Vec<pet_kernel::ports::TargetObservation>, pet_kernel::ports::ToolError> {
        self.inner.auxiliary_targets(prepared, ctx)
    }

    fn observe_auxiliary_targets(
        &self,
        prepared: &pet_kernel::ports::PreparedCall,
        ctx: &pet_kernel::ports::ToolContext,
        expected: &[pet_kernel::ports::TargetObservation],
    ) -> Result<Vec<pet_kernel::ports::TargetObservation>, pet_kernel::ports::ToolError> {
        self.inner
            .observe_auxiliary_targets(prepared, ctx, expected)
    }

    fn prepare(
        &self,
        arguments: &serde_json::Value,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::PreparedCall, pet_kernel::ports::ToolError> {
        self.inner.prepare(arguments, ctx)
    }

    fn recheck(
        &self,
        prepared: &pet_kernel::ports::PreparedCall,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::RecheckOutcome, pet_kernel::ports::ToolError> {
        self.inner.recheck(prepared, ctx)
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a pet_kernel::ports::PreparedCall,
        ctx: pet_kernel::ports::ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, pet_kernel::ports::ToolExecution> {
        self.run(prepared, ctx, cancel, None)
    }

    fn execute_auxiliary_anchored<'a>(
        &'a self,
        prepared: &'a pet_kernel::ports::PreparedCall,
        ctx: pet_kernel::ports::ToolContext,
        cancel: CancelToken,
        authorized_auxiliary: &'a [pet_kernel::ports::TargetObservation],
    ) -> BoxFut<'a, pet_kernel::ports::ToolExecution> {
        self.run(prepared, ctx, cancel, Some(authorized_auxiliary))
    }
}

impl BudgetedTool {
    fn run<'a>(
        &'a self,
        prepared: &'a pet_kernel::ports::PreparedCall,
        ctx: pet_kernel::ports::ToolContext,
        cancel: CancelToken,
        authorized_auxiliary: Option<&'a [pet_kernel::ports::TargetObservation]>,
    ) -> BoxFut<'a, pet_kernel::ports::ToolExecution> {
        Box::pin(async move {
            let name = self.inner.descriptor().name;
            let remaining = self.clock.remaining();
            if remaining.is_zero() {
                // The allowance was already gone before this call: nothing started.
                let execution = self.exhausted(&cancel, &name, false);
                self.note(prepared, &execution, 0);
                return execution;
            }
            let started = Instant::now();
            let running = match authorized_auxiliary {
                Some(authorized) => {
                    self.inner
                        .execute_auxiliary_anchored(prepared, ctx, cancel.clone(), authorized)
                }
                None => self.inner.execute(prepared, ctx, cancel.clone()),
            };
            let bounded = tokio::time::timeout(remaining, running).await;
            let elapsed = started.elapsed();
            self.clock.charge(elapsed);
            let execution = match bounded {
                Ok(execution) => {
                    // A call that completed is progress, so the no-progress bound starts again.
                    // The cumulative mode ignores this: a stated total is not refunded.
                    self.clock.note_progress();
                    execution
                }
                Err(_) => self.exhausted(&cancel, &name, true),
            };
            self.note(prepared, &execution, millis_of(elapsed));
            execution
        })
    }

    /// Writes one line into the child's own tool log.
    ///
    /// Four facts, taken from what the kernel already established: the tool's name, the
    /// `ToolTarget` its `prepare` produced (a normalised target — never the arguments, which are
    /// the parent's authorisation scope rather than the child's biography), the outcome the call
    /// reported, and how long it took. Nothing here is derived from the model's own words.
    fn note(
        &self,
        prepared: &pet_kernel::ports::PreparedCall,
        execution: &pet_kernel::ports::ToolExecution,
        duration_ms: u64,
    ) {
        let _ = self.clock.record(crate::tasks::model::ToolCallRecord {
            tool: prepared.tool_name.clone(),
            target_kind: wire_name(&prepared.target.target_kind),
            target: prepared
                .target
                .normalized_target
                .clone()
                .unwrap_or_default(),
            outcome: wire_name(&execution.outcome),
            error_class: execution
                .error_class
                .as_ref()
                .map(wire_name)
                .filter(|name| !name.is_empty()),
            duration_ms,
        });
    }
}

/// The spelling a closed vocabulary already publishes (`snake_case` by serde), never a second
/// one invented here: a reader comparing these words with the durable event stream must see the
/// same strings.
fn wire_name<T: serde::Serialize>(value: &T) -> String {
    serde_json::to_value(value)
        .ok()
        .and_then(|value| value.as_str().map(str::to_string))
        .unwrap_or_default()
}

fn millis_of(elapsed: std::time::Duration) -> u64 {
    u64::try_from(elapsed.as_millis()).unwrap_or(u64::MAX)
}

/// Applies the tool clock to every tool in a table. Names and descriptors are unchanged, so
/// the read-only filter and the model's own view of the table are unaffected.
pub fn with_tool_clock(table: ToolRegistry, clock: Arc<ToolClock>) -> ToolRegistry {
    let mut kept = ToolRegistry::new();
    for name in table.names() {
        if let Some(tool) = table.get(&name) {
            kept.register(Arc::new(BudgetedTool {
                inner: tool,
                clock: Arc::clone(&clock),
            }));
        }
    }
    kept
}

/// Everything a child turn is built from. Refreshed whenever the parent's runner is rebuilt, so a
/// child always speaks to the provider and the policy the parent is currently using.
#[derive(Clone)]
pub struct TaskRunnerParts {
    pub live_policy: Option<Arc<dyn pet_loop::LivePolicy>>,
    pub store: Store,
    pub provider: Arc<dyn Provider>,
    pub policy: PolicyConfig,
    pub loop_config: LoopConfig,
    pub verifier: Arc<dyn Verifier>,
    pub approvals: Arc<dyn ApprovalBroker>,
    /// Where the child's own frames go. `None` means "nobody is watching" and the child runs
    /// with `NullDisplay`; the page supplies a narrow sink so an expanded subtask can show the
    /// child's live action instead of only what a `task.read` happens to catch.
    pub display: Option<Arc<dyn pet_loop::DisplaySink>>,
    /// Builds the tool table for a workspace. Task tools are deliberately absent.
    pub tools: Arc<dyn Fn(&Path) -> ToolRegistry + Send + Sync>,
    /// The process's cross-turn context memory (CACHE Task 1), shared with the parent's turns so
    /// a resumed child is compared against the request its own previous run made. `None` = a
    /// child runner built without a harness, which is the same as a fresh process.
    pub context_memory: Option<Arc<pet_loop::ContextMemory>>,
    /// Copies each main round's cache-safe prefix for `/btw`, including RPC-driven turns.
    pub request_observer: Option<Arc<dyn pet_loop::RequestObserver>>,
}

impl std::fmt::Debug for TaskRunnerParts {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("TaskRunnerParts")
            .field("provider", &self.provider.provider_id())
            .field("model", &self.loop_config.model_id)
            .finish()
    }
}

/// A provider that spends the parent's budget before it spends the endpoint's tokens.
struct BudgetedProvider {
    inner: Arc<dyn Provider>,
    pool: Arc<Mutex<BudgetPool>>,
    task_id: String,
}

impl Provider for BudgetedProvider {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
        self.inner.model_limits()
    }

    fn model_capabilities(&self) -> Option<pet_kernel::ports::ModelCapabilities> {
        self.inner.model_capabilities()
    }

    fn dispatch_accounting(&self) -> pet_kernel::ports::DispatchAccounting {
        self.inner.dispatch_accounting()
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            let pool = Arc::clone(&self.pool);
            let task_id = self.task_id.clone();
            pet_kernel::ports::with_model_dispatch_authority(
                self.inner.dispatch_accounting(),
                cancel.clone(),
                request.attempts_remaining,
                move || {
                    pool.lock()
                        .expect("budget pool")
                        .charge(&task_id)
                        .map_err(|error| {
                            Box::new(ProviderError::new(
                                ProviderErrorClass::RequestRejected,
                                format!("child budget: {}", error.message()),
                            ))
                        })
                },
                || self.inner.stream(request, sink, cancel),
            )
            .await
        })
    }
}

/// Tools a child never gets in either workspace mode (parent interaction, plan, and scheduling).
/// Writers and executors are withheld separately from `read_only` child tables by effect class.
const CHILD_WITHHELD: &[&str] = &[
    "user.ask",
    "plan.update",
    "task.spawn",
    "task.list",
    "task.read",
    "task.cancel",
    "task.resume",
    "task.send",
    "task.merge",
];

/// Extra names withheld from `read_only` child tables beyond effect-class metadata, applied in
/// full by [`child_tool_table`]. `skill.update` is declared `EffectClass::Read` despite writing
/// skill settings. `recall` resolves its scope to `ctx.identity` (`RecallScope::of`), so in a
/// child session it can only search the child's own branch, never the parent's history: on a
/// first-run child branch without compaction it only pages back tool results already in
/// context. `child_tool_table` enforces this list for `read_only` mode only, so `isolated_write`
/// children are unchanged.
pub const READ_ONLY_WITHHELD: &[&str] = &[
    "fs.write",
    "fs.edit",
    "exec.run",
    "doc.replace",
    pet_tools::SKILL_UPDATE_TOOL,
    "task.spawn",
    "task.cancel",
    "recall",
];

/// The tools an **evaluator** child is offered: the filesystem reader and nothing else.
///
/// This list is applied only when the service marks the child as an evaluator (the flag
/// `spawn_evaluator` sets), never because of a role id: `reviewer` is also a user-defined fish
/// role, and an ordinary task that uses it keeps the table its workspace mode allows.
pub const REVIEWER_TOOL_ALLOWLIST: &[&str] = &["fs.read"];

pub fn reviewer_table(table: ToolRegistry) -> ToolRegistry {
    let mut kept = ToolRegistry::new();
    for name in table.names() {
        if REVIEWER_TOOL_ALLOWLIST.contains(&name.as_str()) {
            if let Some(tool) = table.get(&name) {
                kept.register(tool);
            }
        }
    }
    kept
}

/// One evaluator turn's `fs.read`: the same reader, fenced to the material files **this**
/// evaluation was given.
///
/// The workspace fence (`fs.read`'s own check) says "inside the tree"; a review needs the
/// narrower promise the review path makes — "read only the provided material". The check lives
/// in `prepare`, next to the workspace one, so the refusal is diagnosable before anything is
/// observed and `execute` cannot be reached with a path the fence never saw.
///
/// `allowed` is resolved once, with the same rules `fs.read` uses for its own argument
/// (absolute stays absolute, relative resolves against the workspace root). An empty set is a
/// real set: no file is provided, so no read is allowed.
struct MaterialScopedRead {
    inner: Arc<dyn Tool>,
    allowed: Vec<String>,
}

impl MaterialScopedRead {
    fn new(
        inner: Arc<dyn Tool>,
        workspace_root: &Path,
        materials: &[String],
    ) -> MaterialScopedRead {
        let root = pet_kernel::paths::display_path(workspace_root);
        let allowed = materials
            .iter()
            .map(|material| {
                let resolved = pet_kernel::paths::resolve_against_workspace(&root, material)
                    .unwrap_or_else(|_| material.clone());
                pet_kernel::paths::display_path(Path::new(&resolved))
            })
            .collect();
        MaterialScopedRead { inner, allowed }
    }

    fn refuse(&self, observed: &str) -> pet_kernel::ports::ToolError {
        let what = if self.allowed.is_empty() {
            "no material files were provided to this evaluation".to_string()
        } else {
            format!("the material files are: {}", self.allowed.join(", "))
        };
        pet_kernel::ports::ToolError::invalid_input(format!(
            "{observed} is not one of the material files this evaluation was given ({what}); a \
             reviewer may read only what was provided to it"
        ))
    }

    fn covers(&self, observed: &str) -> bool {
        self.allowed
            .iter()
            .any(|allowed| same_path(allowed, observed))
    }
}

/// Path equality as the filesystem sees it: case-insensitive where the platform is.
fn same_path(left: &str, right: &str) -> bool {
    if cfg!(windows) {
        left.to_lowercase() == right.to_lowercase()
    } else {
        left == right
    }
}

impl Tool for MaterialScopedRead {
    fn descriptor(&self) -> pet_kernel::ports::ToolDescriptor {
        self.inner.descriptor()
    }

    fn rewind_targets(
        &self,
        prepared: &pet_kernel::ports::PreparedCall,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<Vec<pet_kernel::ports::TargetObservation>, pet_kernel::ports::ToolError> {
        self.inner.rewind_targets(prepared, ctx)
    }

    fn before_delivery<'a>(
        &'a self,
        identity: &'a Identity,
    ) -> BoxFut<'a, Result<Option<pet_kernel::ports::ToolCallDraft>, String>> {
        self.inner.before_delivery(identity)
    }

    fn on_turn_end<'a>(&'a self, identity: &'a Identity) -> BoxFut<'a, Vec<String>> {
        self.inner.on_turn_end(identity)
    }

    fn output_schema(&self) -> Option<serde_json::Value> {
        self.inner.output_schema()
    }

    fn full_result_hint(&self) -> Option<pet_kernel::ports::FullResultHint> {
        self.inner.full_result_hint()
    }

    fn without_ui(&self) -> pet_kernel::ports::WithoutUi {
        self.inner.without_ui()
    }

    fn auxiliary_targets(
        &self,
        prepared: &pet_kernel::ports::PreparedCall,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<Vec<pet_kernel::ports::TargetObservation>, pet_kernel::ports::ToolError> {
        self.inner.auxiliary_targets(prepared, ctx)
    }

    fn observe_auxiliary_targets(
        &self,
        prepared: &pet_kernel::ports::PreparedCall,
        ctx: &pet_kernel::ports::ToolContext,
        expected: &[pet_kernel::ports::TargetObservation],
    ) -> Result<Vec<pet_kernel::ports::TargetObservation>, pet_kernel::ports::ToolError> {
        self.inner
            .observe_auxiliary_targets(prepared, ctx, expected)
    }

    fn prepare(
        &self,
        arguments: &serde_json::Value,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::PreparedCall, pet_kernel::ports::ToolError> {
        let prepared = self.inner.prepare(arguments, ctx)?;
        let observed = prepared
            .observation
            .as_ref()
            .map(|observation| observation.normalized.as_str());
        match observed {
            Some(path) if self.covers(path) => Ok(prepared),
            Some(path) => Err(self.refuse(path)),
            None => Err(pet_kernel::ports::ToolError::invalid_input(
                "this read has no resolved target, so it cannot be checked against the \
                 evaluation's material files",
            )),
        }
    }

    fn recheck(
        &self,
        prepared: &pet_kernel::ports::PreparedCall,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::RecheckOutcome, pet_kernel::ports::ToolError> {
        self.inner.recheck(prepared, ctx)
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a pet_kernel::ports::PreparedCall,
        ctx: pet_kernel::ports::ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, pet_kernel::ports::ToolExecution> {
        self.inner.execute(prepared, ctx, cancel)
    }

    fn execute_auxiliary_anchored<'a>(
        &'a self,
        prepared: &'a pet_kernel::ports::PreparedCall,
        ctx: pet_kernel::ports::ToolContext,
        cancel: CancelToken,
        authorized_auxiliary: &'a [pet_kernel::ports::TargetObservation],
    ) -> BoxFut<'a, pet_kernel::ports::ToolExecution> {
        self.inner
            .execute_auxiliary_anchored(prepared, ctx, cancel, authorized_auxiliary)
    }
}

/// The table one **evaluator** child is offered: the allowlist (the filesystem reader and
/// nothing that can change the tree), with the reader fenced to `materials`.
///
/// This is selected by the evaluator flag the service sets at `spawn_evaluator` — never by a
/// role id, because `reviewer` is also a user-defined fish role and an ordinary task that uses
/// it must keep its own policy.
pub fn evaluator_table(
    table: ToolRegistry,
    workspace_root: &Path,
    materials: &[String],
) -> ToolRegistry {
    let kept = reviewer_table(table);
    let mut scoped = ToolRegistry::new();
    for name in kept.names() {
        if let Some(tool) = kept.get(&name) {
            if name == "fs.read" {
                scoped.register(Arc::new(MaterialScopedRead::new(
                    tool,
                    workspace_root,
                    materials,
                )));
            } else {
                scoped.register(tool);
            }
        }
    }
    scoped
}

/// The table a child is actually offered: an evaluator's material reader when the child carries
/// the evaluator flag, and the mode's own table otherwise. Role names are not consulted.
pub fn child_tool_table_for(
    table: ToolRegistry,
    workspace_root: &Path,
    evaluator_materials: Option<&[String]>,
) -> ToolRegistry {
    match evaluator_materials {
        Some(materials) => evaluator_table(table, workspace_root, materials),
        None => table,
    }
}

/// Strips every workspace-writing or process-starting path from a table by effect metadata.
///
/// The gate is the tool descriptor's effect class: `Write`, `Delete` and `Execute` are the
/// effects that can change the shared parent workspace or start a process there (including
/// `exec.start`/`exec.stop`, editors, MCP tools that write even when the server claims
/// `readOnlyHint`, and any future tool). A token without those effects — `fs.read`, `web.*`,
/// `memory.remember`, `exec.list` — does not touch the shared tree or start a
/// process and stays. `skill.update` (declared `EffectClass::Read` but mutating skill settings)
/// stays withheld here. Child-only exclusions from [`READ_ONLY_WITHHELD`] such as `recall` are
/// applied by [`child_tool_table`], not here: `/btw` side conversations also use this function
/// on a branch whose lineage inherits the parent branch, where `recall` can read inherited
/// history. Idempotent: applying it twice is the same table.
pub fn read_only_table(table: ToolRegistry) -> ToolRegistry {
    read_only_table_with(table, &[pet_tools::SKILL_UPDATE_TOOL])
}

fn read_only_table_with(table: ToolRegistry, extra_withheld: &[&str]) -> ToolRegistry {
    let mut kept = ToolRegistry::new();
    for name in table.names() {
        if let Some(tool) = table.get(&name) {
            let descriptor = tool.descriptor();
            if descriptor.effect_class.can_change_workspace()
                || descriptor.effect_class.is_mutating()
                || matches!(
                    descriptor.effect_class,
                    pet_kernel::event::EffectClass::Desktop
                )
                || extra_withheld.contains(&name.as_str())
            {
                continue;
            }
            kept.register(tool);
        }
    }
    kept
}

/// The table one child is offered: no parent-interaction or parent-plan tools, and no writers
/// (or [`READ_ONLY_WITHHELD`]) when the child shares the parent's files. A missing question
/// never falls back to a default answer the user did not give; a child reports that gap in its
/// result instead.
pub fn child_tool_table(
    factory: &Arc<dyn Fn(&Path) -> ToolRegistry + Send + Sync>,
    workspace: &Path,
    mode: crate::tasks::model::WorkspaceMode,
) -> ToolRegistry {
    let table = factory(workspace);
    let mut child_table = ToolRegistry::new();
    for name in table.names() {
        if !CHILD_WITHHELD.contains(&name.as_str()) {
            if let Some(tool) = table.get(&name) {
                child_table.register(tool);
            }
        }
    }
    if mode.may_write() {
        child_table
    } else {
        read_only_table_with(child_table, READ_ONLY_WITHHELD)
    }
}

/// The production child runner.
pub struct TurnChildRunner {
    parts: Arc<Mutex<Option<TaskRunnerParts>>>,
}

impl TurnChildRunner {
    pub fn new(parts: Arc<Mutex<Option<TaskRunnerParts>>>) -> TurnChildRunner {
        TurnChildRunner { parts }
    }

    /// The workspace these parts were built for (F3B C3): the same normalized root the policy
    /// fences children to, so a rebuilt merge proposal looks at the tree the children ran in.
    fn workspace_from_parts(&self) -> Option<PathBuf> {
        let parts = self.current()?;
        Some(PathBuf::from(parts.policy.workspace_root.clone()))
    }

    /// Installs (or refreshes) what child turns are built from. Called at open and on every runner
    /// rebuild, so a configuration change reaches the next child instead of the one after it.
    pub fn set_parts(&self, parts: TaskRunnerParts) {
        *self.parts.lock().expect("task runner parts") = Some(parts);
    }

    fn current(&self) -> Option<TaskRunnerParts> {
        self.parts.lock().expect("task runner parts").clone()
    }
}

/// What one child was pinned with: the exact parts captured at spawn, plus — for a role child —
/// the connection its provider was built from.
///
/// It owns the parts, so the future that runs the child cannot observe a later `set_parts`, and
/// a role's provider was built from the **spawn-time** directory, so a later save cannot reach
/// it either.
pub struct TurnChildPlan {
    parts: TaskRunnerParts,
    connection_id: Option<String>,
    protocol: Option<String>,
}

impl crate::tasks::service::ChildPlan for TurnChildPlan {
    fn identity(&self) -> Option<crate::tasks::model::ChildIdentity> {
        Some(crate::tasks::model::ChildIdentity {
            provider: self.parts.provider.provider_id().to_string(),
            model_id: self.parts.loop_config.model_id.clone(),
            connection_id: self.connection_id.clone(),
            protocol: self.protocol.clone(),
        })
    }

    fn into_run(
        self: Box<Self>,
        ctx: ChildRunContext,
        cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        Box::pin(async move { run_child_parts(self.parts, ctx, cancel).await })
    }
}

impl TurnChildRunner {
    /// The plan for a spawn **without** a role: the parent's own parts, exactly as before.
    fn parent_plan(&self) -> Option<Box<dyn crate::tasks::service::ChildPlan>> {
        let parts = self.current()?;
        Some(Box::new(TurnChildPlan {
            parts,
            connection_id: None,
            protocol: None,
        }))
    }

    /// The plan for a **resumed** child, built from its frozen execution snapshot.
    ///
    /// Same construction as [`TurnChildRunner::role_plan`] (one provider per target, the loop
    /// config's model/capabilities from the resolved target); the only difference is where the
    /// target comes from. The parent's parts are still used for the *budget*: the shared pool is
    /// the actual bound, while a reservation only preallocates headroom and is not a hard child
    /// limit. The model is never inherited.
    fn snapshot_plan(
        &self,
        snapshot: &crate::tasks::model::ExecSnapshot,
        role_id: Option<&str>,
    ) -> Result<Box<dyn crate::tasks::service::ChildPlan>, crate::tasks::TaskError> {
        let refuse = |reason: String| crate::tasks::TaskError::NotResumable {
            task_id: snapshot.model_id.clone(),
            reason,
        };
        let Some(parent) = self.current() else {
            return Err(refuse(
                "this process has no provider configured for child tasks, so the snapshot cannot \
                 be rebuilt"
                    .to_string(),
            ));
        };
        let target = crate::provider_factory::target_from_snapshot(snapshot)
            .map_err(|error| refuse(error.to_string()))?;
        let provider = crate::provider_factory::provider_for(&target)
            .map_err(|error| refuse(error.to_string()))?;
        let mut loop_config = parent.loop_config.clone();
        loop_config.provider_id = provider.provider_id().to_string();
        loop_config.model_id = target.model_id.clone();
        // CACHE Task 1: the role is part of the request's cache identity, so a resume that
        // dropped it would continue the work in a different cache domain than the work it
        // continues.
        loop_config.role_id = resumed_role_id(snapshot, role_id);
        // The connection and endpoint are part of the cache identity, so a resume continues the
        // domain the snapshot recorded rather than whatever this process dials today
        // (CACHE review P2-1 `endpoint-identity-gap`).
        loop_config.connection_id = target.connection_id.clone();
        loop_config.endpoint = target.endpoint.clone();
        loop_config.endpoint_digest = target.endpoint_digest.clone();
        let mut parts = parent;
        parts.provider = provider;
        parts.loop_config = loop_config;
        Ok(Box::new(TurnChildPlan {
            parts,
            connection_id: snapshot.connection_id.clone(),
            protocol: Some(target.protocol.clone()),
        }))
    }

    /// The plan for a fish-school child role: a provider built from the model the automatic
    /// selector chose in **this spawn's** directory, and a loop config that names that model.
    ///
    /// Every piece comes from one resolution (`provider_factory::target_from_document`): protocol
    /// and endpoint from the connection, model id from the reference, window/output and the three
    /// capability states from the model's facts, and the key from the connection's own variable
    /// name. Nothing is inherited from the parent's provider — a role that borrowed the parent's
    /// endpoint or key would be the "same provider under a different name" this design refuses.
    fn role_plan(
        &self,
        parent: &TaskRunnerParts,
        facts: &crate::tasks::service::ChildSpawnFacts,
    ) -> Result<Box<dyn crate::tasks::service::ChildPlan>, crate::tasks::TaskError> {
        let Some(role_id) = facts.role_id.as_deref() else {
            unreachable!("role_plan is only called for a role spawn");
        };
        let Some((connection_id, model_id)) = facts.role_model.as_ref() else {
            return Err(crate::tasks::TaskError::RoleUnbuildable {
                role_id: role_id.to_string(),
                reason: "the role has no model reference".to_string(),
            });
        };
        let target = crate::provider_factory::target_from_document(
            &facts.connections,
            connection_id,
            model_id,
        )
        .map_err(|error| crate::tasks::TaskError::RoleUnbuildable {
            role_id: role_id.to_string(),
            reason: error.to_string(),
        })?;
        let provider = crate::provider_factory::provider_for(&target).map_err(|error| {
            crate::tasks::TaskError::RoleUnbuildable {
                role_id: role_id.to_string(),
                reason: error.to_string(),
            }
        })?;
        // The child's loop config keeps the parent's *budget* settings, but the shared pool is
        // the actual dispatch bound and a reservation is only a soft preallocation. Model,
        // window and capabilities come from the resolved target — one resolution, so the
        // request body and the runtime facts agree.
        let mut loop_config = parent.loop_config.clone();
        loop_config.provider_id = provider.provider_id().to_string();
        loop_config.model_id = target.model_id.clone();
        // CACHE Task 1: the role is part of the request's cache identity, so it is stated
        // here — where the role was resolved — and nowhere inferred later. A snapshot resume
        // leaves it empty: the frozen snapshot records the target (provider, model, protocol,
        // limits) and not the role name, so a resumed child states less than its first run did.
        loop_config.role_id = role_id.to_string();
        // Same rule as the model: the role answered by *this* endpoint is not the role answered
        // by the parent's, so the identity names the one this resolution produced. A role that
        // inherited the parent's endpoint here would book the parent's cache domain.
        loop_config.connection_id = target.connection_id.clone();
        loop_config.endpoint = target.endpoint.clone();
        loop_config.endpoint_digest = target.endpoint_digest.clone();
        let mut parts = parent.clone();
        parts.provider = provider;
        parts.loop_config = loop_config;
        Ok(Box::new(TurnChildPlan {
            parts,
            connection_id: Some(target.connection_id.clone()),
            protocol: Some(target.protocol.clone()),
        }))
    }
}

impl ChildRunner for TurnChildRunner {
    fn workspace_root(&self) -> Option<PathBuf> {
        self.workspace_from_parts()
    }

    /// Pin this spawn. One `current()` per spawn: the identity and the run therefore describe
    /// the same provider, even if `set_parts` lands a moment later. A role spawn never reads the
    /// parent's provider at all — it builds its own from the spawn snapshot.
    fn pin(
        &self,
        facts: &crate::tasks::service::ChildSpawnFacts,
    ) -> Result<Option<Box<dyn crate::tasks::service::ChildPlan>>, crate::tasks::TaskError> {
        // A resume carries the execution target it ran with. Everything — provider, endpoint,
        // protocol, limits, capabilities — is rebuilt from that snapshot, so today's directory
        // and today's parent model cannot replace the brain of a child that already worked.
        if let Some(snapshot) = &facts.snapshot {
            return self
                .snapshot_plan(snapshot, facts.role_id.as_deref())
                .map(Some);
        }
        if facts.role_model.is_none() {
            return Ok(self.parent_plan());
        }
        let Some(parent) = self.current() else {
            return Err(crate::tasks::TaskError::RoleUnbuildable {
                role_id: facts.role_id.clone().unwrap_or_default(),
                reason: "this process has no provider configured for child tasks yet".to_string(),
            });
        };
        self.role_plan(&parent, facts).map(Some)
    }

    fn run(&self, ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        // Delegates to the pinned plan so there is exactly **one** implementation of "what a
        // child runs as" — a second copy would be the drift this seam exists to prevent.
        match self.parent_plan() {
            Some(plan) => plan.into_run(ctx, cancel),
            None => Box::pin(async move {
                ChildRunOutcome::failed(
                    "this process has no provider configured for child tasks yet, so the child \
                     was not started (the parent's own tools still work)",
                )
            }),
        }
    }
}

/// The parent's live policy, rebased to the child workspace and re-confined to the child's
/// hard scope on every read.
///
/// The live source is consulted every time, so a revocation or narrowing reaches a running
/// child; the child's own workspace and scope are applied afterwards and can only narrow, so
/// no parent `host-auto`/`yolo` and no later live read can widen an isolated child back to the
/// parent or outside its `allowedPaths`.
struct ChildPolicy {
    parent: Option<Arc<dyn pet_loop::LivePolicy>>,
    frozen: PolicyConfig,
    workspace_root: String,
    scope_roots: Option<Vec<String>>,
    /// The policy snapshot most recently read by the outer turn (for example the dispatch read
    /// before `tool.prepare`). `ScopedTool::prepare` anchors its admission to this snapshot, so
    /// an outer `host-auto` decision cannot be recorded as a later `workspace` live read.
    last: Mutex<Option<PolicyConfig>>,
    /// The tier ceiling of this child's own turn, taken from the first policy read (the base
    /// policy the child runner starts under). A transient widening in the live parent policy
    /// cannot raise it: every effective read is clamped the same way the outer turn's dispatch
    /// clamps a live widening to its snapshot tier.
    initial_tier: OnceLock<Option<ExecTier>>,
}

impl ChildPolicy {
    fn derived(&self, remember: bool) -> PolicyConfig {
        let base = match &self.parent {
            Some(source) => source.policy_now(),
            None => self.frozen.clone(),
        };
        let mut policy = base.with_workspace_root(&self.workspace_root);
        if let Some(roots) = &self.scope_roots {
            policy = policy.with_child_scope_roots(roots.clone());
        }
        let cap = *self.initial_tier.get_or_init(|| policy.exec_tier_now());
        if policy.exec_tier_rank() > cap.map(ExecTier::rank).unwrap_or(1) {
            policy.exec_tier = cap;
            policy.allow_interpreters = false;
        }
        if remember {
            *self.last.lock().expect("child policy snapshot") = Some(policy.clone());
        }
        policy
    }

    /// A live read for recheck/execute; it must not overwrite the outer snapshot that
    /// `ScopedTool::prepare` anchors against.
    fn derived_now(&self) -> PolicyConfig {
        self.derived(false)
    }

    fn prepare_snapshot(&self) -> PolicyConfig {
        if let Some(policy) = self.last.lock().expect("child policy snapshot").clone() {
            return policy;
        }
        self.derived(true)
    }
}

impl pet_loop::LivePolicy for ChildPolicy {
    fn policy_now(&self) -> PolicyConfig {
        self.derived(true)
    }
}

/// The hard roots this child may touch.
///
/// An isolated-write child always gets a hard root: its `allowedPaths` when stated (resolved
/// against its isolated copy, paths outside it dropped), otherwise the isolated copy itself.
/// A read-only child shares the parent's tree, so `allowedPaths` narrows it when stated; when
/// absent the parent's own reach stands.
fn child_scope_roots(
    workspace_root: &Path,
    mode: crate::tasks::model::WorkspaceMode,
    allowed_paths: &[String],
) -> Option<Vec<String>> {
    let root = pet_kernel::paths::display_path(workspace_root);
    if allowed_paths.is_empty() {
        return mode.may_write().then(|| vec![root]);
    }
    let roots = allowed_paths
        .iter()
        .filter_map(|requested| {
            let resolved = pet_kernel::paths::resolve_against_workspace(&root, requested).ok()?;
            let display = pet_kernel::paths::display_path(Path::new(&resolved));
            path_within_root(&display, &root).then_some(display)
        })
        .collect();
    Some(roots)
}

fn path_within_root(candidate: &str, root: &str) -> bool {
    let fold = |text: &str| {
        let trimmed = text.trim_end_matches(['/', '\\']);
        if cfg!(windows) {
            trimmed.to_lowercase()
        } else {
            trimmed.to_string()
        }
    };
    let candidate = fold(candidate);
    let root = fold(root);
    candidate == root
        || candidate
            .strip_prefix(&root)
            .is_some_and(|rest| rest.starts_with('/'))
}

/// What one admitted child call was checked against at `prepare`.
#[derive(Clone)]
struct CallAdmission {
    tier: Option<ExecTier>,
    auxiliary: Vec<TargetObservation>,
    observed_auxiliary: Option<Vec<TargetObservation>>,
}

/// One child tool wrapped with the child policy's hard scope.
///
/// The permission decision at dispatch already uses this policy; this wrapper asks the same
/// shared `PolicyConfig::scope_refusal` at `prepare`, `recheck`, and `execute`, and re-reads
/// the live policy each time, so a call that was admitted before a live narrowing cannot
/// still execute outside the scope, after its tool was revoked, or after its execution tier
/// narrowed.
struct ScopedTool {
    inner: Arc<dyn Tool>,
    policy: Arc<ChildPolicy>,
    admissions: Arc<Mutex<HashMap<String, CallAdmission>>>,
}

impl ScopedTool {
    fn check_live(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
        policy: &PolicyConfig,
        auxiliary: Option<&[TargetObservation]>,
    ) -> Result<Option<String>, ToolError> {
        let descriptor = self.inner.descriptor();
        if let Some(reason) = policy.withhold_reason(&descriptor) {
            return Ok(Some(format!(
                "{} is not allowed by the child policy now in force: {reason}",
                descriptor.name
            )));
        }
        if let Some(refusal) = policy.scope_refusal(&descriptor, prepared) {
            return Ok(Some(refusal.message));
        }
        let targets = match auxiliary {
            Some(targets) => targets.to_vec(),
            None => self.inner.auxiliary_targets(prepared, ctx)?,
        };
        for target in &targets {
            if let Some(refusal) = policy.auxiliary_scope_refusal(&descriptor, prepared, target) {
                return Ok(Some(refusal.message));
            }
        }
        Ok(None)
    }

    fn tier_narrowed(
        &self,
        prepared: &PreparedCall,
        policy: &PolicyConfig,
        admitted: Option<ExecTier>,
    ) -> Option<String> {
        let descriptor = self.inner.descriptor();
        policy
            .exec_tier_narrowed_refusal(&descriptor, prepared, admitted)
            .map(|refusal| refusal.message)
    }
}

fn auxiliary_changed_refusal(
    admitted: &[TargetObservation],
    current: &[TargetObservation],
) -> Option<String> {
    if admitted.len() != current.len() {
        return Some(
            "the call's auxiliary inputs changed after it was prepared; a fresh decision is \
             required"
                .to_string(),
        );
    }
    for (prepared, observed) in admitted.iter().zip(current) {
        if prepared != observed {
            return Some(format!(
                "auxiliary input {} changed after the call was prepared; refusing before \
                 execution",
                observed.normalized
            ));
        }
    }
    None
}

fn auxiliary_observation_mismatch(
    auxiliary: &[TargetObservation],
    observed: &[TargetObservation],
) -> Option<String> {
    if auxiliary.len() != observed.len() {
        return Some(
            "the call's auxiliary inputs changed while they were being observed; refusing \
             before execution"
                .to_string(),
        );
    }
    for (expected, actual) in auxiliary.iter().zip(observed) {
        if expected.normalized != actual.normalized || expected.target_kind != actual.target_kind {
            return Some(format!(
                "auxiliary input {} moved while it was being observed; refusing before execution",
                actual.normalized
            ));
        }
    }
    None
}

fn auxiliary_version_refusal(
    anchored: &[TargetObservation],
    observed: &[TargetObservation],
) -> Option<String> {
    if anchored.len() != observed.len() {
        return Some(
            "the call's auxiliary inputs changed after they were observed; a fresh decision is \
             required"
                .to_string(),
        );
    }
    for (expected, actual) in anchored.iter().zip(observed) {
        if expected != actual {
            return Some(format!(
                "auxiliary input {} changed after it was authorized (version {} -> {}); a fresh \
                 decision is required",
                actual.normalized,
                expected.version.as_deref().unwrap_or("unstated"),
                actual.version.as_deref().unwrap_or("unstated")
            ));
        }
    }
    None
}

impl Tool for ScopedTool {
    fn descriptor(&self) -> ToolDescriptor {
        self.inner.descriptor()
    }

    fn rewind_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<pet_kernel::ports::TargetObservation>, ToolError> {
        self.inner.rewind_targets(prepared, ctx)
    }

    fn before_delivery<'a>(
        &'a self,
        identity: &'a Identity,
    ) -> BoxFut<'a, Result<Option<pet_kernel::ports::ToolCallDraft>, String>> {
        self.inner.before_delivery(identity)
    }

    fn on_turn_end<'a>(&'a self, identity: &'a Identity) -> BoxFut<'a, Vec<String>> {
        self.inner.on_turn_end(identity)
    }

    fn output_schema(&self) -> Option<serde_json::Value> {
        self.inner.output_schema()
    }

    fn full_result_hint(&self) -> Option<pet_kernel::ports::FullResultHint> {
        self.inner.full_result_hint()
    }

    fn without_ui(&self) -> pet_kernel::ports::WithoutUi {
        self.inner.without_ui()
    }

    fn auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner.auxiliary_targets(prepared, ctx)
    }

    fn observe_auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
        expected: &[TargetObservation],
    ) -> Result<Vec<TargetObservation>, ToolError> {
        // Compare the freshly resolved physical paths against the outer authorized path set
        // and this admission's prepared path set before the inner tool reads any bytes.
        let auxiliary = self.inner.auxiliary_targets(prepared, ctx)?;
        if let Some(message) = auxiliary_observation_mismatch(expected, &auxiliary) {
            return Err(ToolError::invalid_input(message));
        }
        let anchored_auxiliary = self
            .admissions
            .lock()
            .expect("child tool admissions")
            .get(&prepared.operation_id)
            .map(|admission| admission.auxiliary.clone());
        if let Some(anchored) = &anchored_auxiliary {
            if let Some(message) = auxiliary_observation_mismatch(anchored, &auxiliary) {
                return Err(ToolError::invalid_input(message));
            }
        }
        let expected_for_inner = anchored_auxiliary.as_deref().unwrap_or(expected);
        let observed = self
            .inner
            .observe_auxiliary_targets(prepared, ctx, expected_for_inner)?;
        if observed.is_empty() {
            return Ok(observed);
        }
        let mut admissions = self.admissions.lock().expect("child tool admissions");
        if let Some(admission) = admissions.get_mut(&prepared.operation_id) {
            if let Some(message) = auxiliary_observation_mismatch(&admission.auxiliary, &observed) {
                return Err(ToolError::invalid_input(message));
            }
            match admission.observed_auxiliary.clone() {
                Some(anchored) => {
                    if let Some(message) = auxiliary_version_refusal(&anchored, &observed) {
                        return Err(ToolError::invalid_input(message));
                    }
                }
                None => admission.observed_auxiliary = Some(observed.clone()),
            }
        }
        Ok(observed)
    }

    fn prepare(
        &self,
        arguments: &serde_json::Value,
        ctx: &ToolContext,
    ) -> Result<PreparedCall, ToolError> {
        // Anchor the admission to the outer policy snapshot the dispatch is using; any live
        // narrowing after this point is caught by recheck/execute, never recorded as if the
        // call had been admitted under the narrower tier.
        let admitted_policy = self.policy.prepare_snapshot();
        let prepared = self.inner.prepare(arguments, ctx)?;
        let auxiliary = self.inner.auxiliary_targets(&prepared, ctx)?;
        let admission = CallAdmission {
            tier: admitted_policy.exec_tier_now(),
            auxiliary: auxiliary.clone(),
            observed_auxiliary: None,
        };
        if let Some(message) = self.tier_narrowed(&prepared, &admitted_policy, admission.tier) {
            return Err(ToolError::invalid_input(message));
        }
        if let Some(message) =
            self.check_live(&prepared, ctx, &admitted_policy, Some(&auxiliary))?
        {
            return Err(ToolError::invalid_input(message));
        }
        self.admissions
            .lock()
            .expect("child tool admissions")
            .insert(prepared.operation_id.clone(), admission);
        Ok(prepared)
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let live_policy = self.policy.derived_now();
        let admission = self
            .admissions
            .lock()
            .expect("child tool admissions")
            .get(&prepared.operation_id)
            .cloned();
        if let Some(admission) = &admission {
            if let Some(message) = self.tier_narrowed(prepared, &live_policy, admission.tier) {
                return Err(ToolError::invalid_input(message));
            }
        }
        let auxiliary = self.inner.auxiliary_targets(prepared, ctx)?;
        if let Some(admission) = &admission {
            if let Some(message) = auxiliary_changed_refusal(&admission.auxiliary, &auxiliary) {
                return Err(ToolError::invalid_input(message));
            }
        }
        if let Some(message) = self.check_live(prepared, ctx, &live_policy, Some(&auxiliary))? {
            return Err(ToolError::invalid_input(message));
        }
        if !auxiliary.is_empty() {
            // Only after the scope/live checks and path comparison admitted the call: observe
            // what the bytes are now and anchor the version for this admission, or refuse a
            // moved/changed input. The expected paths travel into the tool so it can reject a
            // move before reading any content.
            let expected: &[TargetObservation] = admission
                .as_ref()
                .map(|adm| adm.auxiliary.as_slice())
                .unwrap_or(auxiliary.as_slice());
            let observed = self
                .inner
                .observe_auxiliary_targets(prepared, ctx, expected)?;
            if let Some(message) = auxiliary_observation_mismatch(&auxiliary, &observed) {
                return Err(ToolError::invalid_input(message));
            }
            match admission
                .as_ref()
                .and_then(|adm| adm.observed_auxiliary.as_deref())
            {
                Some(anchored) => {
                    if let Some(message) = auxiliary_version_refusal(anchored, &observed) {
                        return Err(ToolError::invalid_input(message));
                    }
                }
                None => {
                    if let Some(entry) = self
                        .admissions
                        .lock()
                        .expect("child tool admissions")
                        .get_mut(&prepared.operation_id)
                    {
                        entry.observed_auxiliary = Some(observed);
                    }
                }
            }
        }
        self.inner.recheck(prepared, ctx)
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        self.execute_with_anchor(prepared, ctx, cancel, None)
    }

    fn execute_auxiliary_anchored<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
        authorized_auxiliary: &'a [TargetObservation],
    ) -> BoxFut<'a, ToolExecution> {
        self.execute_with_anchor(prepared, ctx, cancel, Some(authorized_auxiliary))
    }
}

impl ScopedTool {
    fn execute_with_anchor<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        mut ctx: ToolContext,
        cancel: CancelToken,
        authorized_auxiliary: Option<&'a [TargetObservation]>,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let admission = self
                .admissions
                .lock()
                .expect("child tool admissions")
                .get(&prepared.operation_id)
                .cloned();
            let live_policy = self.policy.derived_now();
            if ctx.outside_workspace && !live_policy.reach_outside_workspace() {
                ctx.outside_workspace = false;
            }
            ctx.permission_revision = live_policy.permission_revision;
            if let Some(admission) = &admission {
                if let Some(message) = self.tier_narrowed(prepared, &live_policy, admission.tier) {
                    return ToolExecution::not_started(
                        pet_kernel::ErrorClass::PermissionDenied,
                        message,
                    );
                }
            }
            let auxiliary = match self.inner.auxiliary_targets(prepared, &ctx) {
                Ok(auxiliary) => auxiliary,
                Err(error) => {
                    return ToolExecution::not_started(error.class, error.message);
                }
            };
            if let Some(admission) = &admission {
                if let Some(message) = auxiliary_changed_refusal(&admission.auxiliary, &auxiliary) {
                    return ToolExecution::not_started(
                        pet_kernel::ErrorClass::PermissionDenied,
                        message,
                    );
                }
            }
            match self.check_live(prepared, &ctx, &live_policy, Some(&auxiliary)) {
                Ok(Some(message)) => {
                    return ToolExecution::not_started(
                        pet_kernel::ErrorClass::PermissionDenied,
                        message,
                    );
                }
                Ok(None) => {}
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            }
            if !auxiliary.is_empty() {
                let expected: &[TargetObservation] = admission
                    .as_ref()
                    .map(|adm| adm.auxiliary.as_slice())
                    .unwrap_or(auxiliary.as_slice());
                let observed = match self
                    .inner
                    .observe_auxiliary_targets(prepared, &ctx, expected)
                {
                    Ok(observed) => observed,
                    Err(error) => return ToolExecution::not_started(error.class, error.message),
                };
                if let Some(message) = auxiliary_observation_mismatch(&auxiliary, &observed) {
                    return ToolExecution::not_started(
                        pet_kernel::ErrorClass::PermissionDenied,
                        message,
                    );
                }
                match admission
                    .as_ref()
                    .and_then(|adm| adm.observed_auxiliary.as_deref())
                {
                    Some(anchored) => {
                        if let Some(message) = auxiliary_version_refusal(anchored, &observed) {
                            return ToolExecution::not_started(
                                pet_kernel::ErrorClass::PermissionDenied,
                                message,
                            );
                        }
                    }
                    None => {
                        return ToolExecution::not_started(
                            pet_kernel::ErrorClass::PermissionDenied,
                            format!(
                                "auxiliary input {} was not observed before execution; a fresh \
                                 decision is required",
                                auxiliary[0].normalized
                            ),
                        );
                    }
                }
            }
            let execution = match authorized_auxiliary {
                Some(authorized) => {
                    self.inner
                        .execute_auxiliary_anchored(prepared, ctx, cancel, authorized)
                        .await
                }
                None => self.inner.execute(prepared, ctx, cancel).await,
            };
            self.admissions
                .lock()
                .expect("child tool admissions")
                .remove(&prepared.operation_id);
            execution
        })
    }
}

fn scoped_table(table: ToolRegistry, policy: Arc<ChildPolicy>) -> ToolRegistry {
    let mut kept = ToolRegistry::new();
    for name in table.names() {
        if let Some(tool) = table.get(&name) {
            kept.register(Arc::new(ScopedTool {
                inner: tool,
                policy: Arc::clone(&policy),
                admissions: Arc::new(Mutex::new(HashMap::new())),
            }));
        }
    }
    kept
}

/// Rewrites the caller's workspace-root sentence to the child's real workspace.
fn child_caller_prompt(
    parent_prompt: &str,
    parent_workspace: &str,
    child_workspace: &str,
) -> String {
    let child_root = child_workspace.trim_end_matches(['/', '\\']).to_string();
    let mut prompt = parent_prompt.to_string();
    for form in [
        parent_workspace.trim_end_matches(['/', '\\']).to_string(),
        pet_kernel::paths::strip_verbatim(parent_workspace)
            .trim_end_matches(['/', '\\'])
            .to_string(),
        pet_kernel::paths::native_path(parent_workspace)
            .trim_end_matches(['/', '\\'])
            .to_string(),
    ] {
        if !form.is_empty() && prompt.contains(&form) {
            prompt = prompt.replace(&form, &child_root);
        }
    }
    prompt
}

/// The body of a child turn, over the parts it was pinned with.
async fn run_child_parts(
    parts: TaskRunnerParts,
    ctx: ChildRunContext,
    cancel: CancelToken,
) -> ChildRunOutcome {
    if cancel.is_cancelled() {
        return ChildRunOutcome::cancelled("cancelled before the child started");
    }
    let provider: Arc<dyn Provider> = Arc::new(BudgetedProvider {
        inner: Arc::clone(&parts.provider),
        pool: Arc::clone(&ctx.pool),
        task_id: ctx.task_id.clone(),
    });
    // The child's tools and the child's policy must name the same workspace: relative paths
    // resolve against `ToolContext::workspace_root`, which the loop reads from the policy.
    let child_workspace = pet_kernel::paths::display_path(&ctx.workspace_root);
    let scope_roots =
        child_scope_roots(&ctx.workspace_root, ctx.workspace_mode, &ctx.allowed_paths);
    let policy_source = Arc::new(ChildPolicy {
        parent: parts.live_policy.clone(),
        frozen: parts.policy.clone(),
        workspace_root: child_workspace.clone(),
        scope_roots,
        last: Mutex::new(None),
        initial_tier: OnceLock::new(),
    });
    let child_policy = policy_source.derived_now();
    let child_tools = child_tool_table(&parts.tools, &ctx.workspace_root, ctx.workspace_mode);
    let mut child_tools = child_tool_table_for(
        child_tools,
        &ctx.workspace_root,
        ctx.evaluator_materials.as_deref(),
    );
    if ctx.evaluator_materials.is_none() {
        // The one task tool a child is offered: report findings/blockers/progress to the
        // coordinator. The parent's scheduling tools stay absent, so recursion stays structural.
        let binding = ChildResponseBinding::of(&ctx);
        let port: Arc<dyn pet_tools::tasks::TaskRespondControl> =
            Arc::new(ChildRespondPort::new(ctx.task_service.clone(), binding));
        child_tools.register(Arc::new(pet_tools::tasks::TaskRespond::new(port)));
    }
    let child_tools = scoped_table(child_tools, Arc::clone(&policy_source));
    let tools = with_tool_clock(child_tools, Arc::clone(&ctx.limits.tool));
    let mut child_config = child_loop_config(&parts.loop_config, &ctx.limits);
    child_config.system_prompt = child_caller_prompt(
        &child_config.system_prompt,
        &parts.policy.workspace_root,
        &child_workspace,
    );
    let live_policy: Arc<dyn pet_loop::LivePolicy> = policy_source;
    let runner = TurnRunner::new(
        parts.store.clone(),
        provider,
        tools,
        child_policy,
        Arc::clone(&parts.verifier),
        child_config,
    )
    .with_live_policy(live_policy);
    // A child's session is its own key in the shared memory, so a resumed child's first request
    // is compared against the request its previous run made — the pair a hit is measured across.
    let runner = match parts.request_observer.as_ref() {
        Some(observer) => runner.with_request_observer(Arc::clone(observer)),
        None => runner,
    };
    let runner = match parts.context_memory.as_ref() {
        Some(memory) => runner.with_context_memory(Arc::clone(memory)),
        None => runner,
    };
    let runner = if ctx.evaluator_materials.is_none() {
        let published = ctx
            .task_service
            .as_ref()
            .and_then(|service| service.upgrade())
            .and_then(|service| service.published_notifier());
        // The child's next request carries coordinator guidance for its own run **and** the
        // exec terminals of its own branch, through the same receipt/acceptance path the
        // parent uses. Installing only the guidance half left every `exec:` receipt
        // unaccepted, so `wait(any)` in the child repeated the same finished process.
        runner.with_child_results(Arc::new(ChildAsyncInputs::new(
            parts.store.clone(),
            ctx.task_id.clone(),
            ctx.run_generation,
            published,
        )))
    } else {
        runner
    };

    // A child's ids are namespaced by its **run**, not only by its task (F3 Task 4): a resume
    // continues the same child session, but it is a new turn, and the store keys a submission on
    // `(identity, submission id)`. Two runs that reused one id would be the same submission with
    // a different payload, which the dedup table refuses as a conflict — so a resumed child
    // could never take a new prompt through the real runner. Run 0 keeps the ids it always had
    // (`namespaced_child_id` on the task alone), so nothing durable moves for a first run.
    let run_leaf = super::model::run_leaf(&ctx.task_id, ctx.run_index);
    let identity = Identity::new(
        parts.store.profile_id(),
        &format!("instance:{}", parts.store.instance_epoch()),
        parts.store.instance_epoch(),
        "backend:child",
        &ctx.child_session_id,
        &ctx.child_branch_id,
    )
    .with_turn(&crate::tasks::model::namespaced_child_id(
        "turn",
        &ctx.child_session_id,
        &run_leaf,
    ));
    let submission_id =
        crate::tasks::model::namespaced_child_id("submission", &ctx.child_session_id, &run_leaf);
    let payload = serde_json::json!({
        "text": ctx.instruction,
        "taskId": ctx.task_id,
        "parentTurnId": ctx.parent_turn_id,
        "workspaceMode": ctx.workspace_mode.as_str(),
    });
    let dedup = DedupKey::from_identity(&identity, &submission_id);
    let receipt = match parts.store.accept_submission(
        &dedup,
        &payload,
        &pet_store::derive_receipt_id(&dedup),
        None,
    ) {
        Ok(pet_kernel::ports::AcceptOutcome::New(receipt))
        | Ok(pet_kernel::ports::AcceptOutcome::Duplicate(receipt)) => receipt,
        Ok(pet_kernel::ports::AcceptOutcome::Conflict { .. }) => {
            return ChildRunOutcome::failed(
                "the child's submission id already holds another payload",
            );
        }
        Err(error) => {
            return ChildRunOutcome::failed(format!(
                "the child's submission could not be accepted: {error}"
            ));
        }
    };
    let payload_digest = match pet_kernel::canonical::payload_digest(&payload) {
        Ok(digest) => digest,
        Err(error) => {
            return ChildRunOutcome::failed(format!(
                "the child's payload has no canonical digest: {error}"
            ));
        }
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id,
        receipt,
        payload_digest,
        intent_kind: IntentKind::UserMessage,
        // A child task's instruction is model-authored task text (`tasks/service.rs`
        // `request.task`), not a person's submission. Record the machine-authored transport
        // so provenance and memory never treat it as user authorization; real CLI/UI turns
        // keep their own source kind.
        source_kind: Some(pet_kernel::SourceKind::Integration),
        host_system: Some(child_system_section(&ctx)),
        content: ctx.instruction.clone(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: cancel.clone(),
        display: parts
            .display
            .clone()
            .unwrap_or_else(|| Arc::new(pet_loop::NullDisplay)),
        approvals: Arc::clone(&parts.approvals),
        steering: Arc::new(pet_loop::SharedSteering::new()),
    };
    pet_loop::InterruptedUsage::bind_current(&identity);
    let report = match runner.run_turn(request, control).await {
        Ok(report) => report,
        Err(error) => return ChildRunOutcome::failed(format!("the child turn failed: {error}")),
    };

    // A tool-time overrun is decided **first**, before the turn's own vocabulary is read:
    // the wrapper cancelled the token to stop the runaway call, so the loop's word for
    // what happened is `cancelled` — but what actually happened is that a bound ran out,
    // which is a failure the parent has to re-plan around, with the dimension named.
    if ctx.limits.tool.tripped() {
        return ChildRunOutcome::failed(ctx.limits.tool.limit_report());
    }

    // The child's terminal state is not the parent's vocabulary: `child_result_shape` is
    // the one place the two are reconciled, and it returns the verification state with the
    // kind because a parent that reads "committed" alone would treat a proposal as
    // accepted work.
    let unjudged = report
        .reason_codes
        .iter()
        .any(|code| code.code == "verification_inconclusive");
    let delivered = !report.answer.trim().is_empty();
    let (kind, verification_state) = child_result_shape(
        report.terminal_state,
        unjudged,
        delivered,
        report.verification_verdict,
    );
    let changed_paths = if ctx.workspace_mode.may_write() {
        TaskService::changes_of(&ctx, &ctx.workspace_root)
    } else {
        Vec::new()
    };
    let artifact_refs: Vec<ArtifactRef> = changed_paths
        .iter()
        .filter_map(|change| {
            let after = change.after_sha.as_ref()?;
            let bytes = std::fs::metadata(ctx.workspace_root.join(&change.path))
                .map(|meta| meta.len())
                .unwrap_or(0);
            Some(ArtifactRef {
                path: change.path.clone(),
                sha256: after.clone(),
                bytes,
            })
        })
        .collect();
    let answer = report.answer.trim().to_string();
    // A child that did not commit says why in the one line the parent pays for: a
    // reason-code list is cheaper than a transcript, and "failed" alone tells a parent
    // nothing it can act on.
    let reasons: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| match &code.detail {
            Some(detail) => format!("{} ({detail})", code.code),
            None => code.code.clone(),
        })
        .collect();
    let summary = if kind != ResultKind::Committed && !reasons.is_empty() {
        format!("child ended as `{}`: {}", kind.as_str(), reasons.join(", "))
    } else if answer.is_empty() {
        format!(
            "child finished with terminal state `{}` and no text answer; {} request(s) \
                     used, {} path(s) changed",
            kind.as_str(),
            report.model_calls,
            changed_paths.len()
        )
    } else {
        answer
    };
    let summary = if verification_state == VerificationState::Inconclusive
        && kind == ResultKind::Committed
    {
        format!(
            "{summary} (delivered, not independently judged: nothing verified this child's work, so its result is a proposal — verify it before you rely on it)"
        )
    } else {
        summary
    };
    ChildRunOutcome {
        kind,
        summary,
        changed_paths,
        artifact_refs,
        verification_state,
    }
}

/// What a child's finished turn means to its parent.
///
/// A child's terminal state is not the parent's vocabulary, so this is the one place the two are
/// reconciled. Both halves come back together on purpose: a parent that read "committed" without
/// reading the verification state would treat a proposal as accepted work.
///
/// * `completed` → a committed result carrying the child's own verdict as
///   [`VerificationState::ChildSelfReported`], which is recorded and never promoted to parent
///   acceptance.
/// * `delivered_unverified` (W30-N07's fifth state) → a committed result that is **explicitly**
///   [`VerificationState::Unverified`]. The child delivered an answer and nothing judged it, so
///   this is neither a child failure — that would throw away real work — nor a verification pass,
///   which is a claim the child has nothing to back.
/// * `failed` after the loop's own "delivered, nothing judged" ending (A8, reason code
///   `verification_inconclusive`) → committed with the unjudged state recorded, which is the
///   mapping W9-UX established one layer up.
/// * every other ending keeps its own name: a cancel is a cancel, budget exhaustion is a failure
///   the parent has to re-plan around, and a real failure stays a failure.
pub fn child_result_shape(
    terminal: TerminalState,
    unjudged: bool,
    delivered: bool,
    verdict: Option<Verdict>,
) -> (ResultKind, VerificationState) {
    let kind = match terminal {
        TerminalState::Completed => ResultKind::Committed,
        TerminalState::DeliveredUnverified => ResultKind::Committed,
        TerminalState::Cancelled => ResultKind::Cancelled,
        // Budget exhaustion is its own thing rather than a generic failure: the parent needs to
        // know whether to re-plan or to stop.
        TerminalState::BudgetExhausted => ResultKind::Failed,
        TerminalState::Failed if unjudged && delivered => ResultKind::Committed,
        TerminalState::Failed => ResultKind::Failed,
    };
    let verification = match (terminal, verdict) {
        // No judgment was asked for at all, so the committed result is unverified — not a pass,
        // and not a failure either.
        (TerminalState::DeliveredUnverified, _) => VerificationState::Unverified,
        _ if unjudged && delivered && verdict.is_none() => VerificationState::Inconclusive,
        (_, Some(Verdict::Verified)) => VerificationState::ChildSelfReported,
        (_, Some(Verdict::Failed)) => VerificationState::Failed,
        (_, Some(Verdict::Inconclusive)) => VerificationState::Inconclusive,
        // A verdict only the user can give. A child cannot manufacture one, so this is "nobody has
        // decided yet", not a pass.
        (_, Some(Verdict::ManualRequired) | None) => VerificationState::Unverified,
    };
    (kind, verification)
}

/// The role a resumed child runs as: the snapshot's own record first, the row's role view second,
/// nothing third.
///
/// The snapshot is what the child **ran as**; the task row's `TaskIdentity` is what the row still
/// knows. A row written before the snapshot carried a role has neither fact in the snapshot, and
/// the task row is then the honest source — a row that names no role gives an empty one, which is
/// the pre-school behaviour ("this child ran as no configured role") rather than a guess read off
/// today's directory.
pub fn resumed_role_id(
    snapshot: &crate::tasks::model::ExecSnapshot,
    task_role_id: Option<&str>,
) -> String {
    match snapshot
        .role_id
        .as_deref()
        .filter(|role| !role.is_empty())
        .or_else(|| task_role_id.filter(|role| !role.is_empty()))
    {
        Some(role) => role.to_string(),
        None => String::new(),
    }
}

/// The child's loop configuration: the parent's, with the turn's own wall clock narrowed to the
/// child's bound — or with **no** total wall clock when neither side stated one.
///
/// Three cases, and the third is the one that used to be wrong:
///
/// 1. the child has a stated bound: enforce it, narrowed by a parent wall clock the user stated;
/// 2. the parent stated one and the child did not: inherit it (a child cannot outlive the budget
///    the user set for the turn that owns it);
/// 3. neither stated one: the loop must not fall back to its own 30-minute default. The child is
///    governed by its progress/stall ceilings and the shared request pool instead. `resource_budget`
///    is the existing switch for exactly that reading, so no second budget source is introduced.
///
/// The service's outer timer reads the child's own decision (`ChildLimits::wall_clock`); a total
/// inherited from the parent is enforced by the loop, which is where the parent's configuration
/// is known. Neither path invents a default when neither side stated one.
pub fn child_loop_config(parent: &LoopConfig, limits: &ChildLimits) -> LoopConfig {
    let mut config = parent.clone();
    // The parent's **effective** total, not its raw number: `wall_clock_limit_ms` already
    // answers "did anyone state one", so a parent turn that runs without a stated wall clock
    // does not hand its own build default down as if it were a statement.
    let parent_total = parent.wall_clock_limit_ms();
    match limits.wall_clock() {
        Some(child_bound) => {
            let child_ms = u64::try_from(child_bound.as_millis()).unwrap_or(u64::MAX);
            config.budget.max_wall_clock_ms =
                parent_total.map_or(child_ms, |wall| wall.min(child_ms));
            config.wall_clock_explicit = true;
        }
        None => {
            if let Some(parent_wall) = parent_total {
                // The child stated nothing, but the turn that owns it is bounded by a number
                // somebody stated. It still owns the child: inheriting that number is not a
                // default total.
                config.budget.max_wall_clock_ms = parent_wall;
                config.wall_clock_explicit = true;
            } else {
                // No stated total anywhere. `resource_budget` makes `wall_clock_limit_ms()`
                // return `None`; the request limit is still enforced through the shared pool by
                // `BudgetedProvider`, so nothing about the parent's request budget is lost.
                config.resource_budget = true;
                config.wall_clock_explicit = false;
            }
        }
    }
    // The fish-school reminder is the main turn's: a child is already a delegated unit
    // and does not get the "spawn a subtask" reminder on its own writes.
    config.fish_school_enabled = false;
    // Every child turn runs behind `BudgetedProvider`, which charges the pool before the
    // request leaves: a refusal from it is not a request the endpoint saw.
    config.provider_refuses_before_dispatch = true;
    config
}

/// The system section a child gets. Short on purpose: the child is told what it is and what it
/// may not do, and nothing about the parent's private reasoning.
pub fn child_system_section(ctx: &ChildRunContext) -> String {
    let workspace_root = pet_kernel::paths::display_path(&ctx.workspace_root);
    let mut text = String::from(
        "You are a child task of a larger turn. Do the one job you were given and stop. \
         Your result is reported back as a summary plus references; the parent re-reads files \
         itself, so say plainly what you changed and what you could not do.",
    );
    if let Some(role_id) = ctx.role_id.as_deref() {
        if let Some(template) = crate::tasks::roles::builtin_role(role_id) {
            text.push_str(&crate::tasks::roles::role_section(template));
        }
    }
    text.push_str(&format!(" Your workspace root is {workspace_root}."));
    match ctx.workspace_mode {
        crate::tasks::model::WorkspaceMode::ReadOnly => text.push_str(
            " You are in read-only mode: your workspace is shared with the parent, and your tool table has no writer in it at all — no file write, no edit, no shell. Do not \
             write, edit or delete anything. Answer with findings and references; if the job needs changes, say what you would change and let the parent (or an isolated-write task) do it.",
        ),
        crate::tasks::model::WorkspaceMode::IsolatedWrite => text.push_str(
            " You are in an isolated copy of the workspace: write there freely. Nothing you \
             write reaches the user's files until the parent merges it, and the parent may \
             reject your version if it conflicts with another child.",
        ),
    }
    if !ctx.allowed_paths.is_empty() {
        text.push_str(&format!(
            " Stay inside these paths: {}.",
            ctx.allowed_paths.join(", ")
        ));
    }
    // F3 Task 1: the batch brief. A child of a batch is one part of one job, and it cannot see
    // its siblings or the parent's conversation — so the shared goal, the constraints and what
    // counts as done are stated here, plus the rule that gaps go back to the parent instead of
    // to the end user (a child has no channel to the user; asking would be a silent hang).
    if let Some(brief) = &ctx.brief {
        text.push_str(
            " You are one of several children working toward **one shared goal**; this is the shared brief:",
        );
        if !brief.goal.trim().is_empty() {
            text.push_str(&format!(" Goal: {}.", brief.goal.trim()));
        }
        if !brief.constraints.is_empty() {
            text.push_str(&format!(" Constraints: {}.", brief.constraints.join("; ")));
        }
        if !brief.acceptance.is_empty() {
            text.push_str(&format!(" Acceptance: {}.", brief.acceptance.join("; ")));
        }
        text.push_str(
            " Your part is the one job you were given; stay inside it. You do not see the other children's work and you do not see the user or their conversation. If something you need is missing, ambiguous, or outside your part, do not ask the user and do not guess: say plainly what is missing in your result and let the parent decide.",
        );
    }
    // The bounds are stated to the child because a bound it cannot see is one it will run into
    // blindly. "No stated total" is not "do anything": it means progress is the clock, and one
    // silent tool call still has a bound.
    let wall = if ctx.limits.wall_clock_is_unlimited() {
        "no fixed wall-clock limit (keep making progress; the parent may stop you at any time)"
            .to_string()
    } else {
        format!("{} of wall clock", human_duration(ctx.limits.wall_clock_ms))
    };
    let tool = if ctx.limits.tool_time_is_unlimited() {
        format!(
            "no fixed total inside tools (one call that makes no progress for {} is stopped)",
            human_duration(ctx.limits.tool_idle_ms())
        )
    } else {
        format!(
            "{} of time inside tools in total",
            human_duration(ctx.limits.tool_time_ms())
        )
    };
    text.push_str(&format!(
        " You may spend at most {} model request(s), {wall}, and {tool}. You cannot delegate \
         further: you have no tool for creating other tasks.",
        ctx.granted_requests,
    ));
    text
}

/// Milliseconds as the shortest phrase a person reads without converting: `950 ms`, `45 s`,
/// `10 min`.
fn human_duration(millis: u64) -> String {
    if millis < 1_000 {
        format!("{millis} ms")
    } else if millis < 60_000 {
        format!("{} s", millis / 1_000)
    } else {
        format!("{} min", millis / 60_000)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tasks::model::ExecSnapshot;

    /// A tool that does nothing. It exists so a table can hold the writers the evaluator policy
    /// has to remove; only its name is ever read.
    struct StubTool(&'static str);

    impl Tool for StubTool {
        fn descriptor(&self) -> pet_kernel::ports::ToolDescriptor {
            pet_kernel::ports::ToolDescriptor {
                name: self.0.to_string(),
                implementation_version: "test".to_string(),
                effect_class: pet_kernel::event::EffectClass::Write,
                risk_level: pet_kernel::event::RiskLevel::Low,
                read_only: false,
                concurrent_safe: false,
                timeout_ms: 1_000,
                max_output_bytes: 4_096,
                approval_requirement: pet_kernel::ports::ApprovalRequirement::None,
                description: "a stub".to_string(),
                parameters: serde_json::json!({"type": "object"}),
            }
        }

        fn prepare(
            &self,
            _arguments: &serde_json::Value,
            _ctx: &pet_kernel::ports::ToolContext,
        ) -> Result<pet_kernel::ports::PreparedCall, pet_kernel::ports::ToolError> {
            Err(pet_kernel::ports::ToolError::internal(
                "a stub is not called",
            ))
        }

        fn recheck(
            &self,
            _prepared: &pet_kernel::ports::PreparedCall,
            _ctx: &pet_kernel::ports::ToolContext,
        ) -> Result<pet_kernel::ports::RecheckOutcome, pet_kernel::ports::ToolError> {
            Ok(pet_kernel::ports::RecheckOutcome::proceed())
        }

        fn execute<'a>(
            &'a self,
            _prepared: &'a pet_kernel::ports::PreparedCall,
            _ctx: pet_kernel::ports::ToolContext,
            _cancel: CancelToken,
        ) -> BoxFut<'a, pet_kernel::ports::ToolExecution> {
            Box::pin(async {
                pet_kernel::ports::ToolExecution::not_started(
                    pet_kernel::ErrorClass::InternalError,
                    "a stub is not called",
                )
            })
        }
    }

    fn table_with_fs_read_and_writers() -> ToolRegistry {
        let mut table = ToolRegistry::new();
        table.register(Arc::new(pet_tools::FsRead::default()));
        table.register(Arc::new(StubTool("fs.write")));
        table.register(Arc::new(StubTool("exec.run")));
        table
    }

    fn evaluator_workspace(label: &str) -> std::path::PathBuf {
        let root = std::env::temp_dir().join(format!(
            "pet-task-runner-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).expect("workspace");
        std::fs::write(root.join("report.md"), b"the delivered report").expect("material");
        std::fs::write(root.join("private.txt"), b"not provided").expect("private file");
        root
    }

    fn tool_context(root: &Path) -> pet_kernel::ports::ToolContext {
        pet_kernel::ports::ToolContext {
            identity: Identity::new(
                "profile:p",
                "instance:i",
                1,
                "backend:b",
                "session:s",
                "branch:br",
            )
            .with_turn("turn:t")
            .with_operation("operation:o1"),
            workspace_root: root.to_path_buf(),
            permission_revision: 1,
            non_interactive: false,
            outside_workspace: false,
        }
    }

    /// Astra P2-6: the restricted table is selected by the **evaluator flag**, never by a role
    /// name. An ordinary child — including one whose role happens to be called `reviewer` — keeps
    /// the table its workspace mode allows; this function has no role parameter at all, which is
    /// the structural part of that promise.
    #[test]
    fn an_ordinary_child_keeps_the_table_its_mode_allows_whatever_its_role_is_called() {
        let root = evaluator_workspace("ordinary");
        let kept = child_tool_table_for(table_with_fs_read_and_writers(), &root, None);
        assert_eq!(
            kept.names(),
            ["exec.run", "fs.read", "fs.write"],
            "no evaluator flag means no restriction"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn every_child_lacks_parent_interaction_and_plan_tools_in_both_workspace_modes() {
        let root = evaluator_workspace("child-interaction-tools");
        for mode in [
            crate::tasks::WorkspaceMode::ReadOnly,
            crate::tasks::WorkspaceMode::IsolatedWrite,
        ] {
            let factory: Arc<dyn Fn(&Path) -> ToolRegistry + Send + Sync> = Arc::new(|_| {
                let mut table = table_with_fs_read_and_writers();
                table.register(Arc::new(pet_tools::Ask::new()));
                table.register(Arc::new(pet_tools::PlanUpdate));
                table
            });
            let kept = child_tool_table(&factory, &root, mode);
            assert!(!kept.names().contains(&"user.ask".to_string()));
            assert!(!kept.names().contains(&"plan.update".to_string()));
            assert!(kept.names().contains(&"fs.read".to_string()));
            assert_eq!(
                kept.names().contains(&"fs.write".to_string()),
                mode.may_write()
            );
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    struct UnreadRecallSource;

    impl pet_tools::RecallSource for UnreadRecallSource {
        fn recall(
            &self,
            _scope: &pet_tools::RecallScope,
            _query: &pet_tools::RecallQuery,
        ) -> Result<pet_tools::RecallAnswer, pet_tools::RecallFault> {
            unimplemented!("tool-table tests never execute recall")
        }
    }

    fn recall_wired_factory() -> Arc<dyn Fn(&Path) -> ToolRegistry + Send + Sync> {
        Arc::new(|workspace: &Path| {
            pet_tools::registry_with_host(
                workspace,
                pet_tools::HostWiring {
                    recall: Some(Arc::new(UnreadRecallSource)),
                    skill_state: Some(Arc::new(crate::skills_source::NoSkillState)),
                    tasks: None,
                    ..pet_tools::HostWiring::default()
                },
            )
        })
    }

    #[test]
    fn read_only_child_tables_withhold_recall_but_parent_and_isolated_keep_it() {
        let root = evaluator_workspace("child-recall-withheld");
        let factory = recall_wired_factory();
        let parent = factory(&root);
        assert!(
            parent.get(pet_tools::RECALL_TOOL).is_some(),
            "the fixture must wire a real recall descriptor"
        );
        assert!(parent.get(pet_tools::SKILL_UPDATE_TOOL).is_some());

        for role_id in ["reviewer", "planner"] {
            let mode = crate::tasks::roles::builtin_role(role_id)
                .expect("builtin role")
                .workspace_mode;
            let child = child_tool_table(&factory, &root, mode);
            assert!(
                !child
                    .names()
                    .iter()
                    .any(|name| name == pet_tools::RECALL_TOOL),
                "read-only {role_id} child must not be offered recall: {:?}",
                child.names()
            );
            for kept in ["fs.read", "fs.list", "fs.search", "fs.glob"] {
                assert!(child.get(kept).is_some(), "{kept} must stay available");
            }
        }

        let isolated =
            child_tool_table(&factory, &root, crate::tasks::WorkspaceMode::IsolatedWrite);
        assert!(
            isolated.get(pet_tools::RECALL_TOOL).is_some(),
            "isolated_write children keep their previous tool set"
        );
        assert!(isolated.get("fs.write").is_some());

        let shared_read_only = read_only_table(factory(&root));
        assert!(
            shared_read_only.get(pet_tools::RECALL_TOOL).is_some(),
            "generic read_only_table shared with side conversations must not drop recall"
        );
        assert!(
            shared_read_only.get(pet_tools::SKILL_UPDATE_TOOL).is_none(),
            "generic read_only_table must still withhold skill.update"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn read_only_withheld_constant_covers_every_read_only_child_exclusion() {
        assert!(READ_ONLY_WITHHELD.contains(&"recall"));
        let root = evaluator_workspace("read-only-withheld-list");
        let factory = recall_wired_factory();
        let child = child_tool_table(&factory, &root, crate::tasks::WorkspaceMode::ReadOnly);
        for withheld in READ_ONLY_WITHHELD {
            assert!(
                child.get(withheld).is_none(),
                "{withheld} must be withheld from read-only children"
            );
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The evaluator's `fs.read` is the material reader: the file set it was given, and nothing
    /// else — the workspace root is not a permission.
    #[test]
    fn an_evaluator_reads_only_the_material_files_it_was_given() {
        let root = evaluator_workspace("materials");
        let ctx = tool_context(&root);
        let materials = vec!["report.md".to_string()];
        let scoped = evaluator_table(table_with_fs_read_and_writers(), &root, &materials);
        assert_eq!(scoped.names(), ["fs.read"], "only the material reader");
        let read = scoped.get("fs.read").expect("fs.read is registered");

        let allowed = read
            .prepare(&serde_json::json!({"path": "report.md"}), &ctx)
            .expect("the provided material is readable");
        assert_eq!(allowed.tool_name, "fs.read");

        let refused = read
            .prepare(&serde_json::json!({"path": "private.txt"}), &ctx)
            .expect_err("a file that was not provided is not readable");
        assert!(
            refused.message.contains("material"),
            "the refusal names the rule: {}",
            refused.message
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// An evaluator with no materials is not an evaluator with the whole tree: it reads nothing.
    #[test]
    fn an_evaluator_with_no_material_reads_nothing() {
        let root = evaluator_workspace("empty-materials");
        let ctx = tool_context(&root);
        let scoped = evaluator_table(table_with_fs_read_and_writers(), &root, &[]);
        let read = scoped.get("fs.read").expect("fs.read is registered");
        let refused = read
            .prepare(&serde_json::json!({"path": "report.md"}), &ctx)
            .expect_err("an empty material set denies every read");
        assert!(
            refused.message.contains("no material"),
            "the refusal says the set was empty: {}",
            refused.message
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    fn snapshot(role_id: Option<&str>) -> ExecSnapshot {
        ExecSnapshot {
            provider: "openai-compat".to_string(),
            role_id: role_id.map(str::to_string),
            connection_id: Some("conn:work".to_string()),
            model_id: "work-model".to_string(),
            protocol: Some("openai_chat".to_string()),
            base_url: Some("http://127.0.0.1:1/v1".to_string()),
            context_window: Some(131_072),
            max_output_tokens: Some(8_192),
            output_derived: false,
            auth_mode: None,
            facts: serde_json::Value::Null,
            selection_reason: None,
            excluded_candidates: Vec::new(),
        }
    }

    /// CACHE Task 1, item 2: the role is part of the cache identity, so a resume has to run as
    /// the role the first run ran as. The snapshot is what the child **ran as** and the task row
    /// is what the row still knows; the first wins, the second answers for a row older than the
    /// snapshot field, and neither present means "no role", which is the pre-school behaviour.
    #[test]
    fn reviewer_allowlist_is_exactly_the_filesystem_reader() {
        assert_eq!(REVIEWER_TOOL_ALLOWLIST, ["fs.read"]);
    }

    #[test]
    fn a_resumed_child_runs_as_the_role_it_ran_as() {
        assert_eq!(
            resumed_role_id(&snapshot(Some("executor")), Some("reviewer")),
            "executor",
            "the snapshot is the fact; the row cannot override what really ran"
        );
        assert_eq!(
            resumed_role_id(&snapshot(None), Some("executor")),
            "executor",
            "a row written before the snapshot carried a role still proves it"
        );
        assert_eq!(
            resumed_role_id(&snapshot(None), None),
            "",
            "nothing proves a role, so none is claimed"
        );
        assert_eq!(
            resumed_role_id(&snapshot(Some("")), Some("executor")),
            "executor",
            "an empty snapshot role is no role, not a blank one that wins"
        );
        assert_eq!(
            resumed_role_id(&snapshot(Some("executor")), Some("")),
            "executor"
        );
    }

    /// The snapshot's role survives the round trip a restart relies on, and a snapshot written
    /// before the field existed reads back as **unknown**, never as "no role was configured".
    #[test]
    fn an_execution_snapshot_keeps_its_role_across_the_row() {
        let written = serde_json::to_value(snapshot(Some("executor"))).expect("snapshot JSON");
        assert_eq!(written["roleId"], serde_json::json!("executor"));
        let read: ExecSnapshot = serde_json::from_value(written).expect("readable");
        assert_eq!(read.role_id.as_deref(), Some("executor"));

        let mut older = serde_json::to_value(snapshot(None)).expect("snapshot JSON");
        older.as_object_mut().expect("object").remove("roleId");
        let read: ExecSnapshot = serde_json::from_value(older).expect("an older row reads");
        assert_eq!(read.role_id, None);
        assert!(read.is_executable(), "it is still a runnable snapshot");
    }

    struct SwitchLivePolicy {
        policy: Mutex<PolicyConfig>,
    }

    impl pet_loop::LivePolicy for SwitchLivePolicy {
        fn policy_now(&self) -> PolicyConfig {
            self.policy.lock().expect("live policy").clone()
        }
    }

    /// A real `exec.run` prepared under `host-auto`, then narrowed to `workspace` with no
    /// approval record or decision of any kind in between: recheck and execute must both refuse
    /// and the process must never start.
    #[tokio::test]
    async fn scoped_tool_refuses_exec_after_live_tier_narrowing_without_approval() {
        let root = evaluator_workspace("tier-narrow");
        let workspace = pet_kernel::paths::display_path(&root);
        let mut host_auto = PolicyConfig::for_workspace(&workspace, 1);
        host_auto.exec_tier = Some(ExecTier::HostAuto);
        let live = Arc::new(SwitchLivePolicy {
            policy: Mutex::new(host_auto.clone()),
        });
        let parent: Arc<dyn pet_loop::LivePolicy> = live.clone();
        let child_policy: Arc<ChildPolicy> = Arc::new(ChildPolicy {
            parent: Some(parent),
            frozen: host_auto.clone(),
            workspace_root: workspace,
            scope_roots: None,
            last: Mutex::new(None),
            initial_tier: OnceLock::new(),
        });
        let tool = ScopedTool {
            inner: Arc::new(pet_tools::ExecRun) as Arc<dyn Tool>,
            policy: child_policy,
            admissions: Arc::new(Mutex::new(HashMap::new())),
        };
        let ctx = tool_context(&root);
        let (program, args) = if cfg!(windows) {
            ("cmd", vec!["/c", "echo narrowed > tier-marker.txt"])
        } else {
            ("sh", vec!["-c", "echo narrowed > tier-marker.txt"])
        };
        let prepared = tool
            .prepare(&serde_json::json!({"program": program, "args": args}), &ctx)
            .expect("host-auto admits the call");
        let mut narrowed = host_auto;
        narrowed.exec_tier = Some(ExecTier::Workspace);
        *live.policy.lock().expect("live policy") = narrowed;

        let refused = tool
            .recheck(&prepared, &ctx)
            .expect_err("tier narrowing must invalidate the implicit answer");
        assert!(
            refused.message.contains("execution tier")
                && refused.message.contains("fresh decision"),
            "{}",
            refused.message
        );
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_ne!(
            execution.outcome,
            pet_kernel::event::Outcome::Succeeded,
            "execute must refuse the narrowed exec: {execution:?}"
        );
        assert!(
            !root.join("tier-marker.txt").exists(),
            "the refused process must never start"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The outer turn read `host-auto` before the tool call; the live source narrows before
    /// `ScopedTool::prepare` runs. Admission must stay anchored to the outer snapshot
    /// (`host-auto`), not be re-read as `workspace`, and recheck/execute must then catch the
    /// live narrowing and refuse before the process starts.
    #[tokio::test]
    async fn prepare_admission_anchors_outer_policy_snapshot_not_later_live_narrowing() {
        let root = evaluator_workspace("tier-anchor");
        let workspace = pet_kernel::paths::display_path(&root);
        let mut host_auto = PolicyConfig::for_workspace(&workspace, 1);
        host_auto.exec_tier = Some(ExecTier::HostAuto);
        let live = Arc::new(SwitchLivePolicy {
            policy: Mutex::new(host_auto.clone()),
        });
        let parent: Arc<dyn pet_loop::LivePolicy> = live.clone();
        let child_policy: Arc<ChildPolicy> = Arc::new(ChildPolicy {
            parent: Some(parent),
            frozen: host_auto.clone(),
            workspace_root: workspace,
            scope_roots: None,
            last: Mutex::new(None),
            initial_tier: OnceLock::new(),
        });
        let tool = ScopedTool {
            inner: Arc::new(pet_tools::ExecRun) as Arc<dyn Tool>,
            policy: child_policy.clone(),
            admissions: Arc::new(Mutex::new(HashMap::new())),
        };
        // This is the outer dispatch's policy read; it snapshots host-auto for prepare.
        let outer = <ChildPolicy as pet_loop::LivePolicy>::policy_now(&child_policy);
        assert_eq!(outer.exec_tier_now(), Some(ExecTier::HostAuto));

        let mut narrowed = host_auto;
        narrowed.exec_tier = Some(ExecTier::Workspace);
        *live.policy.lock().expect("live policy") = narrowed;

        let ctx = tool_context(&root);
        let (program, args) = if cfg!(windows) {
            ("cmd", vec!["/c", "echo anchored > tier-marker.txt"])
        } else {
            ("sh", vec!["-c", "echo anchored > tier-marker.txt"])
        };
        let prepared = tool
            .prepare(&serde_json::json!({"program": program, "args": args}), &ctx)
            .expect("prepare is anchored to the outer host-auto snapshot");
        let refused = tool
            .recheck(&prepared, &ctx)
            .expect_err("live narrowing after prepare must require a fresh decision");
        assert!(
            refused.message.contains("host-auto")
                && refused.message.contains("workspace")
                && refused.message.contains("fresh decision"),
            "{}",
            refused.message
        );
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_ne!(
            execution.outcome,
            pet_kernel::event::Outcome::Succeeded,
            "execute must refuse the mixed admission state: {execution:?}"
        );
        assert!(
            !root.join("tier-marker.txt").exists(),
            "a process admitted as host-auto must not run after narrowing to workspace"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The child's outer snapshot states `workspace`, and the live parent policy transiently
    /// widens to `host-auto` between reads. Every effective read is clamped to the child's
    /// initial tier ceiling, so prepare anchors `workspace` and a legitimate workspace call is
    /// not falsely refused as a tier narrowing.
    #[tokio::test]
    async fn transient_live_widening_is_clamped_to_child_snapshot_tier() {
        let root = evaluator_workspace("tier-clamp");
        let workspace = pet_kernel::paths::display_path(&root);
        let mut workspace_policy = PolicyConfig::for_workspace(&workspace, 1);
        workspace_policy.exec_tier = Some(ExecTier::Workspace);
        let live = Arc::new(SwitchLivePolicy {
            policy: Mutex::new(workspace_policy.clone()),
        });
        let parent: Arc<dyn pet_loop::LivePolicy> = live.clone();
        let child_policy: Arc<ChildPolicy> = Arc::new(ChildPolicy {
            parent: Some(parent),
            frozen: workspace_policy.clone(),
            workspace_root: workspace.clone(),
            scope_roots: None,
            last: Mutex::new(None),
            initial_tier: OnceLock::new(),
        });
        // The outer turn's snapshot/start read fixes the child's tier ceiling at `workspace`.
        let outer = <ChildPolicy as pet_loop::LivePolicy>::policy_now(&child_policy);
        assert_eq!(outer.exec_tier_now(), Some(ExecTier::Workspace));
        let mut widened = workspace_policy.clone();
        widened.exec_tier = Some(ExecTier::HostAuto);
        *live.policy.lock().expect("live policy") = widened;
        // The transient widening an outer read sees is clamped back to the snapshot tier.
        let transient = <ChildPolicy as pet_loop::LivePolicy>::policy_now(&child_policy);
        assert_eq!(transient.exec_tier_now(), Some(ExecTier::Workspace));
        // The live policy returns to the snapshot tier before the tool is prepared.
        *live.policy.lock().expect("live policy") = workspace_policy;
        let tool = ScopedTool {
            inner: Arc::new(pet_tools::ExecRun) as Arc<dyn Tool>,
            policy: child_policy,
            admissions: Arc::new(Mutex::new(HashMap::new())),
        };
        let ctx = tool_context(&root);
        let (program, args) = if cfg!(windows) {
            ("cmd", vec!["/c", "echo clamped > tier-marker.txt"])
        } else {
            ("sh", vec!["-c", "echo clamped > tier-marker.txt"])
        };
        let prepared = tool
            .prepare(&serde_json::json!({"program": program, "args": args}), &ctx)
            .expect("a workspace call is admitted under the anchored snapshot");
        tool.recheck(&prepared, &ctx)
            .expect("live workspace matches the anchored snapshot");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(
            execution.outcome,
            pet_kernel::event::Outcome::Succeeded,
            "the legitimate workspace process must run: {execution:?}"
        );
        assert!(
            root.join("tier-marker.txt").exists(),
            "the legitimate workspace process must write its marker"
        );
        let _ = std::fs::remove_dir_all(&root);
    }
}
