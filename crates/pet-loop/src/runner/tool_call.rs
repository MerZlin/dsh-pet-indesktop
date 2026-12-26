use super::plan_history::{plan_live_block_for, plan_revision_from_history};
use super::workspace_evidence::{
    adoptable_path, apply_workspace_evidence, exec_host_observation, execution_baseline_bindings,
    execution_committed_paths, execution_scan_coverage, push_identity_path,
    review_workspace_baseline, tracked_baseline_bindings, workspace_change, workspace_path_inside,
    PathFingerprint, WorkspaceChange, WorkspaceRoot,
};
use super::{TurnRunner, TurnSession};
use crate::brokers::{
    in_millis, ApprovalDecision, ApprovalReply, ApprovalRequest, QuestionReply, QuestionRequest,
};
use crate::hooks::{HookPayload, HookPoint, HookStop, HookSubscriptionSnapshot};
use crate::{canonical_facts, succeeded_fact, LoopConfig, LoopError};
use crate::{parallel, progress};
use pet_kernel::artifacts::{ArtifactEntry, WorkspaceChanges};
use pet_kernel::canonical::{payload_digest, sha256_digest};
use pet_kernel::event::{
    ApprovalResponseKind, Category, Decision, DecisionReason, EffectClass, ErrorClass,
    EventEnvelope, OperationState, OperationTransitionPayload, Outcome, PairState,
    PermissionDecisionPayload, ReconcileBlock, ReconcileMethod, ReconcileOwner, ResolvedState,
    RespondedBy, TargetKind, ToolArtifactDropped, ToolArtifactEntry, ToolArtifactRefusal,
    ToolArtifactSummary, ToolCallPayload, ToolResultPayload, ToolTarget, VersionState,
    TOOL_ARTIFACTS_ENTRY_COST, TOOL_ARTIFACTS_MAX_BYTES, TOOL_ARTIFACTS_MAX_ENTRIES,
    TOOL_ARTIFACTS_MAX_PATH_CHARS, TOOL_ARTIFACTS_VERSION,
};
use pet_kernel::ports::{
    ApprovalRequirement, MismatchClass, PermissionMode, PermissionRequest, PreparedCall,
    TargetObservation, ToolCallDraft, ToolContext, ToolDescriptor, ToolExecution, ToolMediaFact,
    VerifySpec,
};
use pet_kernel::question::{QuestionAnswer, QuestionAsk, QuestionStatus};
use pet_kernel::time::now_rfc3339_millis;
use pet_kernel::Identity;
use pet_permission::{
    ApprovalRecord, EvaluationInputs, ExecTier, PolicyConfig, RecheckContext, RecheckVerdict,
};
use pet_store::NewEvent;
use pet_tools::{Plan, PlanRevision, PLAN_TOOL};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::Arc;
use std::time::{Duration, Instant};

/// How often one still-running tool says so.
///
/// Thirty seconds is a tenth of the product's 300 s idle verdict
/// (`pet/assistant/turn_watchdog.py::TERMINAL_IDLE_TIMEOUT`), so a single missed beat is not a
/// timeout and a dead loop still is. The diagnostic lane is droppable and coalesces, so a
/// slow reader loses beats rather than queueing them.
const TOOL_PROGRESS_INTERVAL: Duration = Duration::from_secs(30);

/// Runs one long step and, while it is still running, says so every
/// [`TOOL_PROGRESS_INTERVAL`].
///
/// Why this exists: two steps are allowed to be silent far longer than a model stream is —
/// a tool (`exec.run` can run an active long command indefinitely) and the
/// independent verifier (`PET_VERIFIER_TIMEOUT_MS`: 120 s by default, one hour at its
/// ceiling) — and the product ends a turn after 300 s without an event. So a legitimate long
/// command or verification was indistinguishable from a hung turn and was killed as one
/// (2026-12-11). The signal travels on the *same* `diagnostic` lane the stream watchdog
/// already uses, with the same `progress` kind: one heartbeat source, not a second clock, and
/// one the product already counts as turn progress.
pub(super) async fn with_progress<T>(
    display: Arc<dyn crate::DisplaySink>,
    identity: Identity,
    label: &str,
    running: impl std::future::Future<Output = T>,
) -> T {
    let started = Instant::now();
    let mut tick = tokio::time::interval_at(
        tokio::time::Instant::now() + TOOL_PROGRESS_INTERVAL,
        TOOL_PROGRESS_INTERVAL,
    );
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    tokio::pin!(running);
    loop {
        tokio::select! {
            biased;
            result = &mut running => return result,
            _ = tick.tick() => display.diagnostic(
                &identity,
                "progress",
                &format!(
                    "{label} is still running ({} s elapsed); the turn has not stalled",
                    started.elapsed().as_secs()
                ),
            ),
        }
    }
}

/// The durable, bounded projection of what one execution changed in the workspace.
///
/// The fact comes from the execution's own before/after scan — `workspaceChanges` in
/// `ToolExecution::details` — and never from a second scan here: re-reading the tree at
/// settlement would describe a workspace that may already have moved on, and the record is
/// about what *this execution* established. Folding rather than re-deriving is also what
/// keeps the durable summary and the turn's artifact ledger from disagreeing: both read the
/// same block, once.
///
/// `None` in three cases, each a different fact:
///
/// * the tool's effect class cannot change the workspace (`Read`, `Network`, `Desktop`), so
///   there is nothing a per-file attribution could be about;
/// * the execution reported no scan at all — it never started, or it is a tool that writes
///   one named path and states it through its own payload (`fs.write`, `doc.replace`, whose
///   result payloads are unchanged by this field); or
/// * the block is of a version this build does not understand, which contributes nothing
///   rather than half of something.
///
/// The bounds are applied here, not in the tool: the tool reports the whole difference and
/// this is the layer that decides how much of it fits in a durable record. Nothing is
/// dropped silently — every entry the bounds leave out is counted in `dropped`, `complete`
/// goes false, and `sourceComplete` keeps "the scan was cut short" separate from "this
/// record was cut short".
pub(crate) fn durable_artifact_summary(
    effect: EffectClass,
    details: Option<&Value>,
) -> Option<ToolArtifactSummary> {
    if !effect.can_change_workspace() {
        return None;
    }
    let changes = WorkspaceChanges::from_details(details?)?;
    let mut dropped = ToolArtifactDropped::default();
    let mut budget = TOOL_ARTIFACTS_MAX_BYTES;
    let added: Vec<ToolArtifactEntry> = fold_artifact_entries(
        changes.added.iter().map(|file| ToolArtifactEntry {
            path: file.path.clone(),
            sha256: file.sha256.clone(),
            bytes: file.bytes,
            previous_sha256: None,
        }),
        &mut dropped.added,
        &mut budget,
    );
    let modified: Vec<ToolArtifactEntry> = fold_artifact_entries(
        changes.modified.iter().map(|file| ToolArtifactEntry {
            path: file.path.clone(),
            sha256: file.sha256.clone(),
            bytes: file.bytes,
            previous_sha256: file.previous_sha256.clone(),
        }),
        &mut dropped.modified,
        &mut budget,
    );
    let removed: Vec<ToolArtifactEntry> = fold_artifact_entries(
        changes.removed.iter().map(|file| ToolArtifactEntry {
            path: file.path.clone(),
            sha256: file.sha256.clone(),
            bytes: file.bytes,
            previous_sha256: None,
        }),
        &mut dropped.removed,
        &mut budget,
    );
    let mut refused: Vec<ToolArtifactRefusal> = Vec::new();
    let total = changes.refused.len();
    for (index, entry) in changes.refused.iter().enumerate() {
        let cost = entry.path.chars().count() + TOOL_ARTIFACTS_ENTRY_COST;
        if refused.len() >= TOOL_ARTIFACTS_MAX_ENTRIES
            || entry.path.chars().count() > TOOL_ARTIFACTS_MAX_PATH_CHARS
            || cost > budget
        {
            dropped.refused += total - index;
            break;
        }
        budget -= cost;
        refused.push(ToolArtifactRefusal {
            path: entry.path.clone(),
            reason: entry.reason.reason_code().to_string(),
        });
    }
    Some(ToolArtifactSummary {
        version: TOOL_ARTIFACTS_VERSION.to_string(),
        // Two different losses, one verdict: a caller that reads only `complete` must not
        // treat either a cut scan or a cut record as the whole difference.
        complete: changes.complete && !dropped.any(),
        source_complete: changes.complete,
        root: changes.root.clone(),
        added,
        modified,
        removed,
        refused,
        dropped,
    })
}

/// Takes entries in path order until a bound is reached, then counts the rest.
///
/// The list is a *prefix*, never a sample: a block that skipped a file in the middle while
/// keeping later ones would read as a smaller difference than it is, and no counter beside
/// it could repair that.
fn fold_artifact_entries(
    entries: impl Iterator<Item = ToolArtifactEntry>,
    dropped: &mut usize,
    budget: &mut usize,
) -> Vec<ToolArtifactEntry> {
    let mut kept: Vec<ToolArtifactEntry> = Vec::new();
    let mut seen = 0usize;
    for entry in entries {
        seen += 1;
        let cost = entry.path.chars().count() + TOOL_ARTIFACTS_ENTRY_COST;
        let take = kept.len() < TOOL_ARTIFACTS_MAX_ENTRIES
            && entry.path.chars().count() <= TOOL_ARTIFACTS_MAX_PATH_CHARS
            && cost <= *budget;
        if !take {
            continue;
        }
        *budget -= cost;
        kept.push(entry);
    }
    *dropped += seen - kept.len();
    kept
}

// ---------------------------------------------------------------------------
// The turn's own operation ledger and the cancel resolution it projects
// ---------------------------------------------------------------------------

/// One dispatched tool call, as this turn's own ledger holds it.
///
/// The entry appears when the operation becomes durable (`tool_call` + `intent` in one
/// transaction), learns that the execute barrier was crossed, and is completed by the
/// committed `tool_result`'s outcome and the record's `payload_digest`. It is the only
/// input [`OperationLedger::facts`] and [`OperationLedger::resolutions`] read: no model
/// text, no tool summary, no budget snapshot and no delivery text may become a fact
/// (D4.5-A6 adjudication, `evidence/45/D4.5-A6-PARTIAL-FACTS-2026-11-14.md`).
///
/// Operations the harness answers *before* there is an operation record are not here
/// on purpose: an unknown tool name and a failed `prepare` write a self-paired
/// `unpaired_synthetic` result with no `tool_call`, no intent and no descriptor, so
/// there is no operation — and no effect class the contract could state — to resolve.
pub(crate) struct OperationLedgerEntry {
    operation_id: String,
    tool_name: String,
    effect_class: EffectClass,
    /// An exec command's identity without its deadline. A later successful run of this
    /// command supplies the observation an earlier timed-out run failed to return.
    retry_key: Option<String>,
    /// A `started` transition is durable, so the side effect may have begun.
    started: bool,
    pub(super) outcome: Option<Outcome>,
    pair_state: Option<PairState>,
    /// The class the result carried, when it carried one.
    ///
    /// Read by [`OperationLedger::settled_for_delivery`]: a `not_started` result is only a
    /// refusal the model could correct when the class says the *arguments* were wrong
    /// (`InvalidInput`); a permission or cancel refusal is a different fact about the turn.
    pub(super) error_class: Option<ErrorClass>,
    /// The exit status the result carried, when it carried one.
    ///
    /// `Some` is the harness's own observation that a supervised process terminated and
    /// reported a status; the *code* is data (a search tool with no matches exits 1, and so
    /// does a program that crashed). [`OperationLedger::settled_for_delivery`] reads it
    /// together with the class to tell "the process ran" from "the harness could not run it".
    pub(super) exit_code: Option<i64>,
    /// This operation was refused because its approval expired unanswered (or expired
    /// before the side effect could start). Expiry is not a policy denial: the model may
    /// rework the step, and the earlier expired attempt must not keep the turn out of a
    /// delivered answer; any retry still goes through a fresh approval.
    approval_expired: bool,
    /// The tool's own declaration of whether its side effect had begun.
    ///
    /// The execute barrier is crossed *before* `Tool::execute` runs, so the barrier state
    /// says nothing about a `not_started` result; this is the fact that separates "refused
    /// before anything ran" from "ran, then reported not_started" (`refusals`, and
    /// `rewind_service` / `tasks::runner` read the same declaration for the same question).
    /// `None` on an entry rebuilt from events, which do not carry it.
    pub(super) side_effect_started: Option<bool>,
    /// `payload_digest` of the committed `tool_result` payload — the record's own
    /// digest, recomputable from the durable row by anyone who reads it later.
    result_digest: Option<String>,
    /// What the tool reported about its own process, when it reported anything.
    execution_quiescent: Option<bool>,
    /// How a result-less operation was settled after this ledger was built.
    ///
    /// Only the recovery settlement sets this, and only from the journal's own
    /// `reconciled` transition: a cancel record written after the evidence pass must
    /// state the closure the journal now holds, not the gap it held before. `None` is
    /// every entry a live turn built, because the live ledger always ends with a result.
    closure: Option<ResolvedState>,
}

#[derive(Default)]
pub(crate) struct OperationLedger {
    pub(crate) entries: Vec<OperationLedgerEntry>,
    /// How many operations were dispatched. `entries.len()` must equal it: an operation
    /// that disappears from the list is an unproven stop, not evidence of one, and an
    /// empty list may only answer `all(empty)` when nothing was dispatched at all
    /// (rule C10, `N-EMPTY-QUIESCENT-LIE`).
    dispatched: u64,
}

fn exec_retry_key(
    tool_name: &str,
    arguments: &Value,
    effective_cwd: Option<&str>,
) -> Option<String> {
    if tool_name != "exec.run" {
        return None;
    }
    let program = arguments.get("program")?.as_str()?;
    payload_digest(&json!({
        "program": program,
        "args": arguments.get("args").cloned().unwrap_or(Value::Null),
        "cwd": effective_cwd,
    }))
    .ok()
}

impl OperationLedger {
    fn entry_mut(&mut self, operation_id: &str) -> Option<&mut OperationLedgerEntry> {
        self.entries
            .iter_mut()
            .find(|entry| entry.operation_id == operation_id)
    }

    pub(crate) fn dispatch(
        &mut self,
        operation_id: &str,
        tool_name: &str,
        effect_class: EffectClass,
        retry_key: Option<String>,
    ) {
        self.dispatched += 1;
        self.entries.push(OperationLedgerEntry {
            operation_id: operation_id.to_string(),
            tool_name: tool_name.to_string(),
            effect_class,
            retry_key,
            started: false,
            outcome: None,
            pair_state: None,
            error_class: None,
            exit_code: None,
            approval_expired: false,
            side_effect_started: None,
            result_digest: None,
            execution_quiescent: None,
            closure: None,
        });
    }

    pub(crate) fn crossed_execute_barrier(&mut self, operation_id: &str) {
        if let Some(entry) = self.entry_mut(operation_id) {
            entry.started = true;
        }
    }

    /// Marks an operation whose approval expired: not a policy denial, so it does not
    /// block delivery after the model reworks the step, but it never authorizes a retry.
    pub(crate) fn mark_approval_expired(&mut self, operation_id: &str) {
        if let Some(entry) = self.entry_mut(operation_id) {
            entry.approval_expired = true;
        }
    }

    // One entry is one record: the outcome, its class, what the tool declared about its own
    // effect, the result digest and the quiescence fact belong to the same commit. Splitting
    // them into a second call would invent a write order the record does not have.
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn commit(
        &mut self,
        operation_id: &str,
        outcome: Outcome,
        pair_state: PairState,
        error_class: Option<ErrorClass>,
        exit_code: Option<i64>,
        side_effect_started: Option<bool>,
        result_digest: Option<String>,
        execution_quiescent: Option<bool>,
    ) {
        if let Some(entry) = self.entry_mut(operation_id) {
            entry.outcome = Some(outcome);
            entry.pair_state = Some(pair_state);
            entry.error_class = error_class;
            entry.exit_code = exit_code;
            entry.side_effect_started = side_effect_started;
            entry.result_digest = result_digest;
            entry.execution_quiescent = execution_quiescent;
        }
    }

    /// Whether every operation can stand inside a delivered answer.
    ///
    /// Distinct from [`OperationLedger::execution_quiescent`] on purpose: quiescence asks
    /// whether the operations are *over*, this asks whether any of them was an execution
    /// error the answer would have to report. [`super::refusals`] owns the distinction; an
    /// approval that expired is not a policy denial there, because the model may rework the
    /// step and a retry still has to ask for a fresh approval. An exec timeout is reconciled
    /// only by a later paired, quiescent success of the same command.
    pub(crate) fn settled_for_delivery(&self) -> bool {
        (0..self.entries.len()).all(|index| self.delivery_refusal(index).is_none())
    }

    /// The first operation that keeps the turn out of the neutral state, and why.
    ///
    /// The same reading as [`OperationLedger::settled_for_delivery`], in words: a terminal
    /// that refuses the fifth state has to name the fact that refused it, and computing that
    /// fact twice is how a record ends up naming a reason its own gate never looked at.
    pub(crate) fn unsettled_for_delivery(&self) -> Option<String> {
        (0..self.entries.len()).find_map(|index| self.delivery_refusal(index))
    }

    fn delivery_refusal(&self, index: usize) -> Option<String> {
        let entry = &self.entries[index];
        if entry.approval_expired || self.timeout_reconciled_by_retry(index) {
            return None;
        }
        super::refusals::operation_refusal(&entry.delivery_facts())
    }

    fn timeout_reconciled_by_retry(&self, index: usize) -> bool {
        let entry = &self.entries[index];
        if entry.tool_name != "exec.run"
            || entry.outcome != Some(Outcome::CancelledQuiescent)
            || entry.pair_state != Some(PairState::Paired)
            || entry.error_class != Some(ErrorClass::Timeout)
            || entry.execution_quiescent != Some(true)
        {
            return false;
        }
        let Some(retry_key) = entry.retry_key.as_deref() else {
            return false;
        };
        self.entries[index + 1..].iter().any(|later| {
            later.retry_key.as_deref() == Some(retry_key)
                && later.outcome == Some(Outcome::Succeeded)
                && later.pair_state == Some(PairState::Paired)
                && later.execution_quiescent == Some(true)
        })
    }

    /// The tools whose own timeout is the only reason their result is missing.
    ///
    /// Read for the terminal's words, not its decision (the decision is read from the same
    /// facts above), so a name can only appear here when that reading tolerated the call.
    pub(crate) fn timed_out_for_delivery(&self) -> Vec<String> {
        self.entries
            .iter()
            .filter(|entry| super::refusals::timeout_left_a_read_unread(&entry.delivery_facts()))
            .map(|entry| entry.tool_name.clone())
            .collect()
    }

    /// Whether any entry could still be changed by a closure from the journal.
    ///
    /// The settlement reads the log a second time only when this answers `true`: a turn
    /// whose operations all ended with a result has nothing the evidence pass can close,
    /// and a retry of a settlement that already wrote a synthetic `outcome_unknown` still
    /// does.
    pub(crate) fn needs_closures(&self) -> bool {
        self.entries.iter().any(|entry| {
            entry.closure_row().is_none()
                && matches!(entry.outcome, None | Some(Outcome::OutcomeUnknown))
        })
    }

    /// What the settlement found about operations that never wrote a result.
    ///
    /// The recovery settlement closes result-less operations *after* it builds this
    /// ledger, so its cancel record has to be projected from what the journal holds at
    /// write time. Only an unsettled result is overridden: a durable `tool_result` is the
    /// operation's own answer and outranks a later closure. Only the recovery path calls
    /// this, so a live turn's ledger is unchanged.
    pub(crate) fn apply_closures(
        &mut self,
        closures: &std::collections::BTreeMap<String, ResolvedState>,
    ) {
        for entry in &mut self.entries {
            if !matches!(entry.outcome, None | Some(Outcome::OutcomeUnknown)) {
                continue;
            }
            if let Some(closed) = closures.get(&entry.operation_id) {
                entry.closure = Some(*closed);
            }
        }
    }

    /// The deterministic fact list: one entry per operation that is
    /// `committed_before_cancel`, `succeeded` and carries a result digest.
    pub(crate) fn facts(&self) -> Vec<String> {
        canonical_facts(
            self.entries
                .iter()
                .filter(|entry| matches!(entry.outcome, Some(Outcome::Succeeded)))
                .filter_map(|entry| {
                    entry
                        .result_digest
                        .as_ref()
                        .map(|digest| succeeded_fact(&entry.operation_id, digest))
                }),
        )
    }

    /// One `toolResolution` per dispatched operation, ordered by `operationId`.
    ///
    /// Every value here is a projection of what the turn recorded, and each state is
    /// the one `contracts/turn-lifecycle.schema.json` pins for that combination:
    ///
    /// | ledger | toolState | outcome | quiescent |
    /// |---|---|---|---|
    /// | committed success/failure | `committed_before_cancel` | succeeded/failed | true |
    /// | returned `cancelled_quiescent` | `started_cooperative` | `cancelled_quiescent` | true |
    /// | refused before its side effect | `not_started` / `started_cooperative` | `not_started` | true |
    /// | finished, result not committed | `completed_uncommitted` | `outcome_unknown` | true |
    /// | result unknown, stop unproven | `started_uncooperative` | `outcome_unknown` | false |
    /// | dispatched, never closed | `started_uncooperative` | `outcome_unknown` | false |
    /// | closed after the ledger was built (`not_executed`) | `started_uncooperative` | `cancelled_quiescent` | true |
    /// | closed after the ledger was built (`committed`) | `committed_before_cancel` | `succeeded` | true |
    ///
    /// A settled outcome is `executionQuiescent: true` because the contract already
    /// requires exactly that of a settled `tool_result` (`contracts/tool.schema.json`,
    /// permission.md P52): the check belongs to the tool result, and this record does
    /// not invent a second answer to it.
    pub(crate) fn resolutions(&self) -> Vec<Value> {
        let mut entries: Vec<&OperationLedgerEntry> = self.entries.iter().collect();
        entries.sort_by(|left, right| {
            left.operation_id
                .as_bytes()
                .cmp(right.operation_id.as_bytes())
        });
        entries.iter().map(|entry| entry.resolution()).collect()
    }

    /// `all(resolutions)`, with the empty case answered by a fact rather than by the
    /// empty conjunction: the list is empty only if nothing was ever dispatched.
    pub(crate) fn execution_quiescent(&self) -> bool {
        if (self.entries.len() as u64) != self.dispatched {
            return false;
        }
        self.entries
            .iter()
            .all(|entry| entry.resolution_quiescent())
    }

    pub(crate) fn side_effect_unknown(&self) -> bool {
        self.entries.iter().any(|entry| {
            entry.closure_row().is_none()
                && (matches!(entry.outcome, Some(Outcome::OutcomeUnknown))
                    || entry.outcome.is_none())
        })
    }
}

impl OperationLedgerEntry {
    /// This entry as the delivery question reads it (`refusals::OperationFacts`).
    ///
    /// The descriptor's effect class travels with the result's own facts: "what the tool could
    /// touch" is what lets a timeout be read as a missing read instead of a possibly
    /// half-written file.
    fn delivery_facts(&self) -> super::refusals::OperationFacts<'_> {
        super::refusals::OperationFacts {
            tool_name: &self.tool_name,
            effect_class: self.effect_class,
            outcome: self.outcome,
            pair_state: self.pair_state,
            error_class: self.error_class,
            exit_code: self.exit_code,
            side_effect_started: self.side_effect_started,
            execution_quiescent: self.execution_quiescent,
        }
    }

    /// The resolution of an operation the settlement closed after this ledger was built.
    ///
    /// `not_executed` is cell C of `turn-lifecycle.md` §4.2: the operation crossed the
    /// execute barrier and never reported, and the read-only pass found nothing it left
    /// behind, so it is quiescent with no side effect to reconcile. `committed` is cell F.
    /// `unknown` is not a closure this record may claim, so it keeps the ledger's answer.
    fn closure_row(&self) -> Option<(&'static str, &'static str, &'static str, &'static str)> {
        match self.closure {
            Some(ResolvedState::Committed) => Some((
                "committed_before_cancel",
                "succeeded",
                "paired",
                "not_applicable",
            )),
            Some(ResolvedState::NotExecuted) => Some((
                "started_uncooperative",
                "cancelled_quiescent",
                "paired",
                "not_applicable",
            )),
            Some(ResolvedState::Unknown) | None => None,
        }
    }

    fn resolution_quiescent(&self) -> bool {
        if self.closure_row().is_some() {
            // The journal already settled this operation: nothing about it is still
            // running, and nothing about it is still unknown.
            return true;
        }
        match self.outcome {
            // Settled: the tool result itself had to attest the stop.
            Some(Outcome::Succeeded)
            | Some(Outcome::Failed)
            | Some(Outcome::NotStarted)
            | Some(Outcome::CancelledQuiescent) => true,
            Some(Outcome::OutcomeUnknown) => self.execution_quiescent.unwrap_or(false),
            // Dispatched and never closed: nobody proved anything.
            None => false,
        }
    }

    fn resolution(&self) -> Value {
        let quiescent = self.resolution_quiescent();
        let (tool_state, outcome, pair_state, late_result_policy) = match self.closure_row() {
            Some(row) => row,
            None => match self.outcome {
                Some(Outcome::Succeeded) => (
                    "committed_before_cancel",
                    "succeeded",
                    "paired",
                    "not_applicable",
                ),
                Some(Outcome::Failed) => (
                    "committed_before_cancel",
                    "failed",
                    "paired",
                    "not_applicable",
                ),
                Some(Outcome::CancelledQuiescent) => (
                    "started_cooperative",
                    "cancelled_quiescent",
                    "paired",
                    "not_applicable",
                ),
                Some(Outcome::NotStarted) => {
                    // The execute barrier decides what to call this: nothing ran, and the
                    // tool either never got the call or refused it at a safe point.
                    (
                        if self.started {
                            "started_cooperative"
                        } else {
                            "not_started"
                        },
                        "not_started",
                        "paired",
                        "not_applicable",
                    )
                }
                Some(Outcome::OutcomeUnknown) => (
                    if quiescent {
                        "completed_uncommitted"
                    } else {
                        "started_uncooperative"
                    },
                    "outcome_unknown",
                    "audit_only",
                    "audit_only",
                ),
                None => (
                    "started_uncooperative",
                    "outcome_unknown",
                    "audit_only",
                    "audit_only",
                ),
            },
        };
        let side_effect_unknown = outcome == "outcome_unknown";
        json!({
            "operationId": self.operation_id,
            "toolName": self.tool_name,
            "effectClass": self.effect_class,
            "toolState": tool_state,
            "outcome": outcome,
            "pairState": pair_state,
            "syntheticResult": false,
            "executionQuiescent": quiescent,
            // `leaseReleased` follows the attested stop, never the logical seal: an
            // unproven stop keeps the conflicting branch lease (D4.5-A6).
            "leaseReleased": quiescent,
            "sideEffectUnknown": side_effect_unknown,
            "reconcileRequired": side_effect_unknown,
            "lateResultPolicy": late_result_policy,
            // Per-operation stop times are not recorded anywhere in this build; the
            // turn-level `quiescentAt` carries the moment the owner attested, and the
            // durable `tool_result` rows carry each tool's own `recordedAt`. A null
            // here says "not recorded", not "still running" — that is
            // `executionQuiescent`.
            "quiescentAt": Value::Null,
        })
    }
}

/// One call the model asked for that was refused before any operation existed (H0-A07/B03).
///
/// Only what this turn's terminal classification reads; the model-facing pair itself
/// is projected from the durable `unpaired_synthetic` `tool_result` by `pet-context`.
#[derive(Clone, Debug)]
pub(super) struct RejectedCall {
    pub(super) tool_name: String,
    /// Why the call was refused. Only `InvalidInput` refusals may stand beside a delivered
    /// answer ([`super::refusals::call_refused`]); a permission or cancel refusal may not.
    pub(super) error_class: ErrorClass,
}

/// A call that has crossed the execute barrier and has not yet run its side effect (P1-9).
///
/// This is precisely the part of a call that can run beside another one. Everything above the
/// barrier — intent, permission decision, approval, the rewind snapshot, the exec-point
/// recheck, `authorized` and `started` — has already happened and is on the record. What is
/// left is the side effect and its result.
///
/// The fields are **owned** rather than borrowed from the session, because a batch hands this
/// to a future that runs while the session writes another call's records. `descriptor` and
/// `prepared` travel with it so the result is written from the same bytes the authorization
/// was given for, never from a second lookup that could have moved.
struct StartedCall {
    tool: Arc<dyn pet_kernel::ports::Tool>,
    descriptor: ToolDescriptor,
    /// The call as it will run: the arguments validation passed, after any tool-side
    /// rewrite. Kept because `Starting` runs here, after the barrier, and a hook that speaks
    /// at that point is talking about this call — its `prepared` call no longer carries the
    /// `call_index` the model used.
    draft: ToolCallDraft,
    prepared: PreparedCall,
    tool_context: ToolContext,
    operation_id: String,
    /// The permission request id this call was decided under.
    ///
    /// Kept so the question can be asked after the `Starting` gate —
    /// `ask_person_for_started` writes `question_pending` against it, and that write has to
    /// land after the gate let the call through.
    request_id: String,
    operation_identity: Identity,
    rewind: Option<Arc<dyn pet_kernel::ports::RewindPort>>,
    rewind_prepared: Option<Value>,
    /// Fingerprints of the review-tracked workspace paths, taken after every gate and
    /// immediately before this call's side effect, so a skipped scan directory cannot hide
    /// a changed deliverable.
    review_workspace_before: Vec<(String, PathFingerprint)>,
    /// Whether a relevant deliverable path could not be kept in the point-fingerprint set
    /// before this call ran; a complete-looking scan is not proof of no change then.
    review_tracking_overflow: bool,
    /// What the exec-point questions were answered on, so they can be asked again after a
    /// gate that waited without re-deriving the decision.
    facts: ExecPointFacts,
}

/// The facts the last questions before a side effect are asked on.
///
/// Carried on [`StartedCall`] because `Starting` and `BeforeExecute` are host extension points
/// that may wait: the policy, the approval and the target can all move while one of them does,
/// so the same questions are asked again after each that answered. Everything here is what the
/// decision was taken on — not a second read of it.
struct ExecPointFacts {
    /// The ask list the call was decided under, so a rule that *newly* requires approval is
    /// visible as a change rather than as a policy that always said so.
    ask_tools_at_decision: Vec<String>,
    /// Whether the allow that authorized this call was the policy's own tool allow, so a
    /// later narrowing of that list is visible.
    relies_on_tool_allow: bool,
    /// The approval a person gave for these bytes, when they gave one.
    approval: Option<ApprovalRecord>,
    /// The effective execution tier the decision was taken under, after the snapshot ceiling
    /// was applied. A later narrowing of this tier voids an implicit tier-granted answer even
    /// when no approval record exists.
    exec_tier_at_decision: Option<ExecTier>,
    /// The auxiliary inputs as resolved when the decision was taken (paths only, no reads).
    auxiliary_decision: Vec<TargetObservation>,
    /// The auxiliary inputs observed after the decision admitted the call, with the versions
    /// and identities the execution point must still match.
    auxiliary_observed: Vec<TargetObservation>,
}

fn auxiliary_paths_changed(admitted: &[TargetObservation], current: &[TargetObservation]) -> bool {
    admitted.len() != current.len()
        || admitted.iter().zip(current).any(|(left, right)| {
            left.normalized != right.normalized || left.target_kind != right.target_kind
        })
}

fn auxiliary_observation_refusal(
    paths: &[TargetObservation],
    observed: &[TargetObservation],
) -> Option<String> {
    if paths.len() != observed.len() {
        return Some(
            "the call's auxiliary inputs changed while they were being observed; refusing \
             before execution"
                .to_string(),
        );
    }
    for (expected, actual) in paths.iter().zip(observed) {
        if expected.normalized != actual.normalized || expected.target_kind != actual.target_kind {
            return Some(format!(
                "auxiliary input {} moved while it was being observed; refusing before execution",
                actual.normalized
            ));
        }
    }
    None
}

fn auxiliary_version_drift(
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

/// Why the exec-point questions refused a call, and what the record has to say about it.
struct ExecPointRefusal {
    summary: String,
    /// Set when the refusal came from a policy generation other than the one the turn started
    /// under; written to the audit trail after the result, the order the pre-barrier read has
    /// always used.
    audit_policy_revision: Option<u64>,
    /// Set when this refusal spends the human's answer, so no verification follow-up may ride
    /// it.
    follow_up_blocked: Option<String>,
}

/// What a tool-side hook point decided about the call the loop was dispatching.
///
/// `Continue` is the ordinary answer, so a turn with nothing registered keeps the shape it
/// had: the two stopping variants are only reachable through a registered hook.
pub(super) enum ToolStop {
    Continue,
    /// The turn was cancelled while a hook ran. The call is settled as cancelled and the
    /// turn settles as cancelled, which outranks the hook's own timeout or decision.
    Cancelled,
    /// The turn's wall clock ran out while a hook ran. The call is settled as never started
    /// (class `Timeout`) and the turn ends with the budget terminal — this is the budget's
    /// fact, not a hook fault, so no `hook.failed` row and no policy apply.
    OutOfTime,
    /// A hook refused the point. The call is settled as never started, and the turn ends
    /// the way a policy denial does (`tool_policy_denied`).
    Blocked {
        point: HookPoint,
        hook_id: String,
        reason: String,
    },
}

/// One execution a session subscribed to [`HookPoint::AfterExecute`] for.
///
/// `finish_tool_call` answers `Some` only when the point had someone to run for this group.
/// The execution itself travels, not a copy: the hook's read-only view borrows the tool's
/// return, so this value is the same allocation the tool produced, kept alive until the whole
/// group is written down. A session with nothing registered never builds one.
pub(super) struct ExecutedCall {
    pub(super) operation_id: String,
    pub(super) tool_name: String,
    pub(super) execution: ToolExecution,
}

/// What one `close_operation` committed, as [`HookPoint::Observe`] has to read it.
///
/// Built from the same typed payload the durable record carries (the event is serialized from
/// it, not decoded back into it) and the state the same commit set on the operation row. A
/// caller that did not execute a tool drops it; nothing here is a second projection.
pub(super) struct CommittedResult {
    pub(super) payload: ToolResultPayload,
    /// The row's state after everything this close wrote: `Committed`, `Unknown`, or `Intent`
    /// for a `not_started` result (the execute barrier decides which of the two `not_started`
    /// shapes a call gets, and both leave the row at `intent`).
    pub(super) state: OperationState,
}

/// What one finished execution hands back to the dispatch group.
///
/// The receipt is taken whether or not anyone subscribed — both halves are values the finish
/// already built — but each half is kept only for a point the group actually had a subscriber
/// for. A session with neither subscription gets two `None`s and no view is ever built.
///
/// The two subscriptions travel with the receipt because delivery needs the same answer the
/// retention decision used: a handler that registered while the group ran is outside it, so
/// delivery may not ask the registry again who is there now.
pub(super) struct FinishReceipt {
    pub(super) after_execute: Option<ExecutedCall>,
    pub(super) observe: Option<CommittedResult>,
    pub(super) subscriptions: ResultSubscriptions,
}

/// Which registrations a dispatch group's two result points may reach, frozen once per group.
///
/// Each half is the group's answer from before its first result was written: the same value
/// decides whether the receipt keeps an execution or a committed payload
/// ([`HookSubscriptionSnapshot::wants_result`]) and which registrations delivery may enter.
/// Cloned per call of a batch, because one group's answer serves every call it dispatches.
#[derive(Clone, Debug)]
pub(super) struct ResultSubscriptions {
    pub(super) after_execute: HookSubscriptionSnapshot,
    pub(super) observe: HookSubscriptionSnapshot,
}

/// One tool-side point's answer for one call.
enum ToolPointOutcome {
    /// The chain let the call through; the draft is the call as the chain left it.
    Continue(ToolCallDraft),
    /// The point stopped the turn.
    Stop(ToolStop),
}

/// What one of the two gates behind the execute barrier did for one call.
struct GateOutcome {
    /// Whether a chain was registered **when the gate was entered**. A hook can pause itself,
    /// unregister itself or time out while it runs, and the registry read afterwards would then
    /// answer "nothing was ever registered here" — which is the one answer that must not skip
    /// the recheck the wait it just served made necessary.
    entered_chain: bool,
    /// The stop that closed this call, if the point stopped it.
    stop: Option<ToolStop>,
}

/// What one step of a call came to, as far as dispatching it is concerned.
enum CallDispatch {
    /// Finished above the barrier: refused, unknown, unparsable, not offered, revoked or
    /// cancelled. The model's answer and the durable record are already written.
    Settled,
    /// A tool-side hook stopped the turn at this call; the call itself is already settled
    /// and the caller must end the turn.
    Refused(ToolStop),
    /// Authorized and started: the side effect is the only thing left.
    Started(Box<StartedCall>),
}

/// Shape check used by the transport before it trusts a tool target.
pub fn target_is_known(prepared: &PreparedCall) -> bool {
    !matches!(prepared.target.target_kind, TargetKind::Unknown)
        || prepared.target.normalized_target.is_some()
}

pub fn version_state_name(state: VersionState) -> &'static str {
    match state {
        VersionState::Present => "present",
        VersionState::Absent => "absent",
        VersionState::Unknown => "unknown",
    }
}

pub fn effect_needs_approval(requirement: ApprovalRequirement, effect: EffectClass) -> bool {
    match requirement {
        ApprovalRequirement::None => false,
        ApprovalRequirement::OnMutation => effect.is_mutating(),
        ApprovalRequirement::Always => true,
    }
}

/// The error class a call carries when a tool-side hook stopped it before its side effect.
fn unstarted_class(stop: &ToolStop) -> ErrorClass {
    match stop {
        ToolStop::Cancelled => ErrorClass::Cancelled,
        // The call was never executed, but the reason is the turn's clock rather than a
        // person, a policy or a stop request.
        ToolStop::OutOfTime => ErrorClass::Timeout,
        ToolStop::Blocked { .. } | ToolStop::Continue => ErrorClass::PermissionDenied,
    }
}

/// What the record says about the call the hook itself stopped at `Starting`.
fn unstarted_by_hook(tool: &str, stop: &ToolStop) -> String {
    match stop {
        ToolStop::Blocked {
            point,
            hook_id,
            reason,
        } => format!(
            "{tool} was not started: a policy hook refused it at {} ({hook_id}): {}",
            point.as_str(),
            crate::bounded(reason, crate::REASON_DETAIL_LIMIT)
        ),
        ToolStop::Cancelled => {
            format!("{tool} was not started: the turn was cancelled before its side effect began")
        }
        ToolStop::OutOfTime => format!(
            "{tool} was not started: the turn's wall clock ran out while a hook was running"
        ),
        ToolStop::Continue => format!("{tool} was not started"),
    }
}

/// What the record says when an approval expired instead of being denied: the call did not
/// run, and the model may rework it only by asking for a fresh approval.
fn approval_expired_summary(tool: &str, detail: Option<&str>) -> String {
    match detail {
        Some(detail) => format!(
            "approval for {tool} expired before its side effect started: {detail}; no side \
             effect was started. Call it again to request a fresh approval."
        ),
        None => format!(
            "approval for {tool} expired before an answer; no side effect was started. Call it \
             again to request a fresh approval."
        ),
    }
}

/// What the record says about a sibling the same stop caught before its side effect.
fn unstarted_sibling(tool: &str, stop: &ToolStop) -> String {
    match stop {
        ToolStop::Blocked { point, .. } => format!(
            "{tool} was not started: the turn stopped at {} before this call's side effect began",
            point.as_str()
        ),
        ToolStop::Cancelled => format!(
            "{tool} was not started: the turn was cancelled before its side effect began"
        ),
        ToolStop::OutOfTime => format!(
            "{tool} was not started: the turn's wall clock ran out before this call's side effect began"
        ),
        ToolStop::Continue => format!("{tool} was not started"),
    }
}

/// Hands one call's rewind document to the service, when it prepared one.
///
/// One implementation for both halves of a call: a call whose side effect ran settles with
/// its execution, and a call closed before its side effect settles with
/// `ToolExecution::not_started` (see [`settle_unstarted_rewind`]). A settlement
/// that cannot be written stops the caller rather than leaving the row to the fold.
fn settle_rewind(
    service: &Arc<dyn pet_kernel::ports::RewindPort>,
    identity: &Identity,
    document: Value,
    execution: &ToolExecution,
) -> Result<(), LoopError> {
    service
        .settle(identity, document, execution)
        .map_err(|error| LoopError::Internal(format!("rewind settlement failed: {error}")))
}

/// Settles a `prepared` rewind document for a call that never ran.
///
/// Both halves of a call own such a document: one closed behind its execute barrier (a
/// `Starting`/`BeforeExecute` stop, or the recheck that follows those gates) and one closed on
/// its way to the barrier — cancelled, or refused by the first exec-point read. The row
/// `rewind.prepare` wrote says a write may have happened, which the fold reads as "this path
/// may have changed": settling it with `ToolExecution::not_started` is what makes the fold
/// skip it and keep the credential of an earlier write to the same path.
///
/// One implementation for both, because the obligation is one fact about the record and two
/// answers to "is this row settled" is how one of them ends up missing.
fn settle_unstarted_rewind(
    rewind: &Option<Arc<dyn pet_kernel::ports::RewindPort>>,
    document: Option<&Value>,
    identity: &Identity,
    summary: &str,
    class: ErrorClass,
) -> Result<(), LoopError> {
    match (rewind, document) {
        (Some(service), Some(document)) => settle_rewind(
            service,
            identity,
            document.clone(),
            &ToolExecution::not_started(class, summary),
        ),
        _ => Ok(()),
    }
}

impl TurnRunner {
    /// Records a result that arrived after its turn was sealed. It can only enter
    /// the audit trail: no turn advance, no second paired result.
    ///
    /// The row is identified by the operation it reports on, not by the clock: a retry of the
    /// same delivery answers with the row the first attempt wrote, and a second delivery that
    /// says something different about that operation is a conflict rather than a second fact.
    pub fn record_late_result(
        &self,
        identity: &Identity,
        operation_id: &str,
        outcome: Outcome,
        summary: &str,
    ) -> Result<EventEnvelope, LoopError> {
        let (event, _published) =
            self.record_late_result_published(identity, operation_id, outcome, summary, &|_| {})?;
        Ok(event)
    }

    /// The same record, handing every envelope its publish step made visible to `published`.
    ///
    /// Publication runs as a watermark, so publishing this row also publishes whatever other
    /// producers left durable and unpublished before it. Those rows are theirs, and dropping
    /// them here would make them visible in replay and missing from the live stream.
    ///
    /// Returns this call's own row and the batch, both in log order.
    pub fn record_late_result_published(
        &self,
        identity: &Identity,
        operation_id: &str,
        outcome: Outcome,
        summary: &str,
        published: &dyn Fn(&EventEnvelope),
    ) -> Result<(EventEnvelope, Vec<EventEnvelope>), LoopError> {
        let turn_id = identity
            .turn_id
            .clone()
            .ok_or_else(|| LoopError::Internal("late results need a turnId".to_string()))?;
        let turn = self.store.turn(&turn_id)?;
        // No row and no terminal are the same answer to this call: there is no sealed turn to
        // audit the result against, so it has nowhere to go. The wording is the one the live
        // path already uses for that state.
        let Some(turn) = turn else {
            return Err(LoopError::Internal(format!(
                "turn {turn_id} is not terminal; a late result has nowhere to be audited"
            )));
        };
        // The audit row is filed in the turn's own branch. An identity naming another branch
        // would leave the fact in a log the turn does not own, where no reader of that turn
        // would find it — and the write would look like an ordinary append.
        if turn.session_id != identity.session_id || turn.branch_id != identity.branch_id {
            return Err(LoopError::Internal(format!(
                "late result for turn {turn_id} names {}/{} but the turn lives in {}/{}",
                identity.session_id, identity.branch_id, turn.session_id, turn.branch_id
            )));
        }
        if turn.terminal_state.is_none() {
            return Err(LoopError::Internal(format!(
                "turn {turn_id} is not terminal; a late result has nowhere to be audited"
            )));
        }
        if let Some(named) = identity.operation_id.as_deref() {
            if named != operation_id {
                return Err(LoopError::Internal(format!(
                    "late result identity names {named} but the result is for {operation_id}"
                )));
            }
        }
        if let Some(operation) = self.store.operation(operation_id)? {
            if operation.turn_id != turn_id
                || operation.session_id != identity.session_id
                || operation.branch_id != identity.branch_id
            {
                return Err(LoopError::Internal(format!(
                    "operation {operation_id} belongs to {} in {}/{}, not to turn {turn_id} \
                     in {}/{}",
                    operation.turn_id,
                    operation.session_id,
                    operation.branch_id,
                    identity.session_id,
                    identity.branch_id
                )));
            }
        }
        let payload = serde_json::to_value(ToolResultPayload {
            operation_id: operation_id.to_string(),
            outcome,
            pair_state: PairState::AuditOnly,
            tool_name: None,
            target: None,
            output_ref: None,
            output_digest: None,
            summary: Some(summary.to_string()),
            media: None,
            // Nothing executed in *this* process, so no scan of the tree survives to fold:
            // absent is the honest state, and "nothing changed" would be a claim about a
            // tree nobody looked at.
            artifacts: None,
            plan_revision: None,
            exit_code: None,
            error_class: None,
            truncated: None,
            execution_quiescent: None,
            late_notice: Some(true),
        })
        .expect("payload serializes");
        let event_id = late_result_event_id(identity, operation_id);
        let session = identity.session_id.clone();
        let branch = identity.branch_id.clone();
        let identity = identity.clone();
        self.store
            .with_branch_publish_lock(&session, &branch, |gate| {
                let existing = match gate.event_by_id(&event_id)? {
                    Some(existing) => existing,
                    None => gate
                        .append_events(vec![NewEvent::new(
                            event_id.clone(),
                            Category::ToolResult,
                            &identity,
                            payload.clone(),
                        )])?
                        .first()
                        .cloned()
                        .ok_or_else(|| {
                            pet_store::StoreError::IllegalState(
                                "the late result produced no event".to_string(),
                            )
                        })?,
                };
                if existing.payload != payload {
                    return Err(pet_store::StoreError::IllegalState(format!(
                        "operation {operation_id} already has a late result with a different \
                         outcome or summary; the record is append-only and a second claim about \
                         one operation is a conflict, not an update"
                    )));
                }
                let published_now = gate.publish_through(&session, &branch, existing.sequence)?;
                for event in &published_now {
                    published(event);
                }
                // The row was published by this step or by an earlier one; either way it is
                // not read back here, because a read between publish and this answer is a
                // step that can fail after the fact is durable.
                let own = published_now
                    .iter()
                    .find(|event| event.event_id == existing.event_id)
                    .cloned()
                    .unwrap_or(existing);
                Ok((own, published_now))
            })
            .map_err(LoopError::Store)
    }
}

/// The durable id of one late delivery: the operation it reports on, in its own turn and
/// branch.
///
/// The clock cannot be part of this. A retry after a failed publish would mint a second id for
/// one fact, and two deliveries in the same millisecond would collide under the id's unique
/// constraint.
fn late_result_event_id(identity: &Identity, operation_id: &str) -> String {
    let turn_id = identity.turn_id.as_deref().unwrap_or_default();
    format!(
        "event:late-{}",
        pet_kernel::canonical::sha256_digest(
            format!(
                "late|{}|{}|{}|{}|{}",
                identity.profile_id, identity.session_id, identity.branch_id, turn_id, operation_id
            )
            .as_bytes()
        )
        .trim_start_matches("sha256:")
    )
}

impl LoopConfig {
    fn approval_timeout_ms(&self) -> u64 {
        self.approval_timeout_ms
    }
}

/// The window between a batch's two cancel checks.
///
/// Read as: the call that was just prepared has crossed its execute barrier, and the next call
/// of the group has not been prepared yet. A stop landing here is only reachable from another
/// thread — the seam is how a test puts it exactly here instead of hoping for a timing — and it
/// is inert unless armed (`pet_kernel::failpoint`).
pub(super) const BATCH_BETWEEN_CANCEL_CHECKS: &str = "loop.batch.between_cancel_checks";

/// Attaches the server's revision to a `plan.update` snapshot and returns the bytes a result
/// must store, together with that revision as the records after it state it.
///
/// One serialization of the revision serves both the stored bytes and the later records, so a
/// reader checking the blob and a reader following the revision see the same statement.
pub(super) fn rewrite_plan_update_snapshot(
    snapshot: &mut Value,
    revision: &PlanRevision,
) -> Result<(Vec<u8>, Value), LoopError> {
    snapshot["revision"] = Value::from(revision.revision);
    let revision_value =
        serde_json::to_value(revision).map_err(|error| LoopError::Internal(error.to_string()))?;
    snapshot["planRevision"] = revision_value.clone();
    let bytes = serde_json::to_vec_pretty(snapshot)
        .map_err(|error| LoopError::Internal(error.to_string()))?;
    Ok((bytes, revision_value))
}

/// The digest a `tool_result` states for its output: the digest of the blob its `outputRef`
/// names.
///
/// Derived from the reference and nothing else, and only after the last step that can replace
/// it (a `plan.update` rewrite). The tool's own `output_digest` is a different fact — the bytes
/// it handed over — and it stays with `progress_digest`, a stall heuristic rather than a
/// statement about what is stored.
fn output_digest_for(output_ref: Option<&pet_kernel::BlobRef>) -> Option<String> {
    output_ref.map(|reference| reference.digest.clone())
}

/// Whether a tool result may be replayed into the model's history.
///
/// Mirrors the history reader's rule: an audit-only or unknown result is not a model
/// answer, while a paired or synthetic-unpaired result is. Media collected from an
/// execution follows the same rule, so the picture and its answer always travel together.
fn result_is_model_visible(outcome: Outcome, pair_state: PairState) -> bool {
    matches!(pair_state, PairState::Paired | PairState::UnpairedSynthetic)
        && !matches!(outcome, Outcome::OutcomeUnknown)
}

/// Whether two media facts describe the same media from the same source.
fn same_media_identity(left: &ToolMediaFact, right: &ToolMediaFact) -> bool {
    left.kind == right.kind
        && left.source == right.source
        && left.sha256 == right.sha256
        && left.wire_sha256 == right.wire_sha256
}

/// The most UTF-8 characters a refused call's `toolName` keeps in the result record.
///
/// The schema bounds `toolName` to 128 characters; an overlong name from a model must
/// not make the durable record fail validation.
const REJECTED_TOOL_NAME_MAX_CHARS: usize = 128;

/// The most characters a safe rejected target label may carry.
const REJECTED_TARGET_MAX_CHARS: usize = 256;

/// The most characters a safe bare program name may carry.
const REJECTED_PROGRAM_MAX_CHARS: usize = 64;

/// Cleaned single-line text for a refused target, or `None` when empty.
fn rejected_target_text(value: &str) -> Option<String> {
    let cleaned: String = value
        .chars()
        .map(|character| {
            if character.is_control() {
                ' '
            } else {
                character
            }
        })
        .collect();
    let trimmed = cleaned.trim();
    if trimmed.is_empty() {
        return None;
    }
    Some(trimmed.to_string())
}

/// A safe relative path target, or `None` for absolute/drive/`..`/`~` paths.
///
/// The record only preserves a simple workspace-relative target: it must not start
/// with a path separator, must not carry a drive prefix (`:`), must not contain a `..`
/// segment or `~`, and after control-character cleaning must be at most 256 chars.
/// Anything else is dropped rather than guessed at or partially redacted.
fn safe_rejected_path(value: &str) -> Option<String> {
    let cleaned = rejected_target_text(value)?;
    if cleaned.chars().count() > REJECTED_TARGET_MAX_CHARS {
        return None;
    }
    if cleaned.starts_with('/') || cleaned.starts_with('\\') {
        return None;
    }
    if cleaned.contains(':') || cleaned.contains('~') {
        return None;
    }
    if cleaned.split(['/', '\\']).any(|segment| segment == "..") {
        return None;
    }
    Some(cleaned)
}

/// A safe bare program name for a refused `exec.*` call, or `None` for a path.
///
/// Only a program name such as `node`, `python` or `cmd` (no `/`, `\` or `:`, at most
/// 64 chars) is recorded; an absolute or relative program path is dropped.
fn safe_rejected_program(value: &str) -> Option<String> {
    let cleaned = rejected_target_text(value)?;
    if cleaned.chars().count() > REJECTED_PROGRAM_MAX_CHARS {
        return None;
    }
    if cleaned.contains('/') || cleaned.contains('\\') || cleaned.contains(':') {
        return None;
    }
    if cleaned == "." || cleaned == ".." {
        return None;
    }
    Some(cleaned)
}

/// The `toolName` field a refused call records: char-safe truncated to the schema limit.
fn rejected_tool_name(tool_name: &str) -> String {
    tool_name
        .chars()
        .take(REJECTED_TOOL_NAME_MAX_CHARS)
        .collect()
}

/// Extracts a safe target identity from a refused call's arguments.
///
/// Only known, non-sensitive argument fields are read (a simple relative path for
/// file/directory tools, a bare program name for `exec.run`/`exec.start`). File
/// contents, command arguments, memory text, absolute/home paths, schedule payloads
/// and any `*save*` tool are never projected; `None` is returned when no safe target
/// can be stated.
fn rejected_call_target(tool_name: &str, arguments: &Value) -> Option<ToolTarget> {
    let lowered = tool_name.to_ascii_lowercase();
    if lowered.starts_with("schedule.")
        || lowered.contains("save")
        || lowered.contains("secret")
        || lowered.starts_with("config.")
    {
        return None;
    }
    let path_kind = match tool_name {
        "fs.read" | "fs.write" | "fs.edit" | "doc.read" | "doc.replace" => Some(TargetKind::File),
        "fs.list" | "fs.search" | "fs.glob" => Some(TargetKind::Directory),
        _ => None,
    };
    if let Some(kind) = path_kind {
        let normalized = arguments
            .get("path")
            .and_then(Value::as_str)
            .and_then(safe_rejected_path)?;
        return Some(ToolTarget {
            target_kind: kind,
            normalized_target: Some(normalized),
            version_state: None,
            target_version: None,
        });
    }
    if matches!(tool_name, "exec.run" | "exec.start") {
        let normalized = arguments
            .get("program")
            .and_then(Value::as_str)
            .and_then(safe_rejected_program)?;
        return Some(ToolTarget {
            target_kind: TargetKind::Process,
            normalized_target: Some(normalized),
            version_state: None,
            target_version: None,
        });
    }
    None
}

impl<'a> TurnSession<'a> {
    /// States, in the record, that a decision was taken against a policy generation other
    /// than the one this turn started under.
    ///
    /// Without this row a revocation inside a turn would be visible only as a refusal,
    /// and a reader could not tell it from a policy that was always that way.
    fn audit_policy_read(&mut self, operation_id: &str, revision: u64) {
        let mut detail = self
            .snapshot
            .audit_detail("dispatch", Some(self.turn_id.as_str()), None);
        detail["operationId"] = Value::String(operation_id.to_string());
        detail["livePolicyRevision"] = Value::from(revision);
        if let Err(error) = self.store().audit("runtime_snapshot", detail) {
            self.control.display.diagnostic(
                &self.identity,
                "warning",
                &format!(
                    "{operation_id}: the policy generation change to {revision} could not be \
                     written to the audit trail ({error})"
                ),
            );
        }
    }

    /// Records a call refused before an operation exists: the durable fact and the terminal-ledger fact.
    ///
    /// The durable half is unchanged from H0-A07 (`unpaired_synthetic`, no `tool_call`,
    /// no intent, no effect class). It carries the refused call's known identity
    /// (`toolName`, and a safe `target` when one can be read from the arguments) and
    /// the bounded refusal `summary`; `pet-context` pairs that row into model history
    /// without raw arguments. In memory only name and class remain for terminal checks.
    async fn record_rejected_call(
        &mut self,
        operation_id: &str,
        tool_name: &str,
        arguments: &Value,
        error_class: ErrorClass,
        summary: String,
    ) -> Result<(), LoopError> {
        let payload = serde_json::to_value(ToolResultPayload {
            operation_id: operation_id.to_string(),
            outcome: Outcome::NotStarted,
            pair_state: PairState::UnpairedSynthetic,
            tool_name: Some(rejected_tool_name(tool_name)),
            target: rejected_call_target(tool_name, arguments),
            output_ref: None,
            output_digest: None,
            summary: Some(summary),
            exit_code: None,
            error_class: Some(error_class),
            truncated: None,
            execution_quiescent: None,
            late_notice: None,
            media: None,
            // Refused before the execution point: there is no workspace to attribute.
            artifacts: None,
            plan_revision: None,
        })
        .expect("payload serializes");
        let identity = self.identity.clone().with_operation(operation_id);
        self.emit(Category::ToolResult, &identity, payload).await?;
        self.rejected_calls.push(RejectedCall {
            tool_name: tool_name.to_string(),
            error_class,
        });
        Ok(())
    }

    /// Records the calls of one round that the turn stopped before reaching.
    ///
    /// A model reply may ask for several tools and the loop runs them one at a time, so a
    /// stop that lands while one of them is running leaves the rest with **no** record at
    /// all: no `tool_call`, no intent, no result. The store then says the model asked for
    /// fewer things than it did, and a reader of the turn has no way to know what was
    /// dropped on the floor.
    ///
    /// Each remaining call gets the shape `contracts/turn-lifecycle.md` §3.1 already gives
    /// this case — tool state **A**: `outcome: not_started`, `pairState:
    /// unpaired_synthetic`, class `cancelled`. Nothing is invented to fill the gap: rule
    /// C5 keeps a synthetic result out of `toolResolutions` precisely because there is no
    /// descriptor and therefore no `effectClass` to declare (`N-SYNTHETIC-RESOLVED`).
    pub(super) async fn record_cancelled_calls(
        &mut self,
        drafts: &[ToolCallDraft],
    ) -> Result<(), LoopError> {
        for draft in drafts {
            let operation_id = self.next_operation_id();
            self.record_rejected_call(
                &operation_id,
                &draft.tool_name,
                &draft.arguments,
                ErrorClass::Cancelled,
                format!(
                    "{} was not started: the turn was cancelled while an earlier call of the \
                     same reply was still running",
                    draft.tool_name
                ),
            )
            .await?;
        }
        Ok(())
    }

    /// Records the calls of one round that a tool-side hook stopped the turn before reaching.
    ///
    /// The same shape as [`TurnSession::record_cancelled_calls`] and for the same reason, with
    /// the class the model has to act on: a policy refused the reply, so these calls were not
    /// malformed and not cancelled — they were never given a chance to run.
    pub(super) async fn record_blocked_calls(
        &mut self,
        drafts: &[ToolCallDraft],
        point: HookPoint,
        hook_id: &str,
        _reason: &str,
    ) -> Result<(), LoopError> {
        for draft in drafts {
            let operation_id = self.next_operation_id();
            let summary = format!(
                "{} was not started: a policy hook refused the reply at {} ({hook_id})",
                draft.tool_name,
                point.as_str()
            );
            self.record_rejected_call(
                &operation_id,
                &draft.tool_name,
                &draft.arguments,
                ErrorClass::PermissionDenied,
                summary,
            )
            .await?;
        }
        Ok(())
    }

    /// Records the calls of one round that the turn's wall clock stopped before reaching.
    ///
    /// The same shape as [`TurnSession::record_cancelled_calls`], with the class that says why
    /// nothing ran: the turn ran out of time, not a person and not a stop request. The turn
    /// ends with the budget terminal, so these records exist so the reply is not reported as
    /// asking for fewer calls than it did.
    pub(super) async fn record_timed_out_calls(
        &mut self,
        drafts: &[ToolCallDraft],
    ) -> Result<(), LoopError> {
        for draft in drafts {
            let operation_id = self.next_operation_id();
            self.record_rejected_call(
                &operation_id,
                &draft.tool_name,
                &draft.arguments,
                ErrorClass::Timeout,
                format!(
                    "{} was not started: the turn's wall clock ran out while a hook was running",
                    draft.tool_name
                ),
            )
            .await?;
        }
        Ok(())
    }

    /// The next operation id of this turn, in dispatch order.
    fn next_operation_id(&mut self) -> String {
        self.operation_seq += 1;
        format!("operation:{}-{}", self.turn_suffix, self.operation_seq)
    }

    // -- tool-side hook points -------------------------------------------

    /// Runs one tool-side point for one call.
    ///
    /// The call travels in [`HookPayload::calls`] — the same field, and therefore the same
    /// legality rule, the batch point already uses — so a hook sees what it is deciding about
    /// and states what it changes. A directive stated here rides the next request, the way a
    /// loop-side point's already does.
    async fn tool_point(
        &mut self,
        point: HookPoint,
        draft: &ToolCallDraft,
    ) -> Result<ToolPointOutcome, LoopError> {
        let payload = HookPayload {
            calls: Some(vec![draft.clone()]),
            ..HookPayload::default()
        };
        match self.hook_point(point, payload).await? {
            HookStop::Continue(payload) => {
                if payload.directive.is_some() {
                    self.hook_directive = payload.directive;
                }
                // The registry holds a rewrite to one call of one identity, so the chain can
                // only hand back the call it was given, possibly with other arguments.
                let effective = match payload.calls {
                    Some(mut calls) if calls.len() == 1 => calls.remove(0),
                    _ => draft.clone(),
                };
                Ok(ToolPointOutcome::Continue(effective))
            }
            HookStop::Cancelled => Ok(ToolPointOutcome::Stop(ToolStop::Cancelled)),
            HookStop::OutOfTime => Ok(ToolPointOutcome::Stop(ToolStop::OutOfTime)),
            HookStop::Blocked { hook_id, reason } => {
                Ok(ToolPointOutcome::Stop(ToolStop::Blocked {
                    point,
                    hook_id,
                    reason,
                }))
            }
        }
    }

    /// Validates one call's arguments, recording the model-facing refusal when the tool
    /// rejects them. `None` means the call is settled and must not run.
    ///
    /// One implementation for both reads: `Validating` runs before this call, and a
    /// `Permitting` rewrite goes through it again — the rule that whatever runs has passed
    /// the tool's own argument check is the same rule both times.
    async fn prepare_call(
        &mut self,
        tool: &dyn pet_kernel::ports::Tool,
        draft: &ToolCallDraft,
        tool_context: &ToolContext,
        operation_id: &str,
    ) -> Result<Option<(PreparedCall, Vec<TargetObservation>)>, LoopError> {
        match tool.prepare(&draft.arguments, tool_context) {
            Ok(prepared) => match tool.auxiliary_targets(&prepared, tool_context) {
                Ok(auxiliary) => Ok(Some((prepared, auxiliary))),
                Err(error) => {
                    self.record_rejected_call(
                        operation_id,
                        &draft.tool_name,
                        &draft.arguments,
                        error.class,
                        error.message,
                    )
                    .await?;
                    Ok(None)
                }
            },
            Err(error) => {
                self.record_rejected_call(
                    operation_id,
                    &draft.tool_name,
                    &draft.arguments,
                    error.class,
                    error.message,
                )
                .await?;
                Ok(None)
            }
        }
    }

    /// Records a call a tool-side hook stopped before the harness dispatched it.
    ///
    /// There is no operation yet at `Validating` or `Permitting`, so the record has the shape
    /// every pre-dispatch refusal has: a synthetic result with no `toolCall`, an intent or an
    /// effect class to resolve.
    async fn record_stopped_call(
        &mut self,
        operation_id: &str,
        draft: &ToolCallDraft,
        stop: &ToolStop,
    ) -> Result<(), LoopError> {
        match stop {
            ToolStop::Blocked {
                point,
                hook_id,
                reason: _,
            } => {
                self.record_rejected_call(
                    operation_id,
                    &draft.tool_name,
                    &draft.arguments,
                    ErrorClass::PermissionDenied,
                    format!(
                        "{} was not started: a policy hook refused it at {} ({hook_id})",
                        draft.tool_name,
                        point.as_str()
                    ),
                )
                .await
            }
            ToolStop::Cancelled => {
                self.record_rejected_call(
                    operation_id,
                    &draft.tool_name,
                    &draft.arguments,
                    ErrorClass::Cancelled,
                    format!(
                        "{} was not started: the turn was cancelled while a hook was running",
                        draft.tool_name
                    ),
                )
                .await
            }
            ToolStop::OutOfTime => {
                self.record_rejected_call(
                    operation_id,
                    &draft.tool_name,
                    &draft.arguments,
                    ErrorClass::Timeout,
                    format!(
                        "{} was not started: the turn's wall clock ran out while a hook was running",
                        draft.tool_name
                    ),
                )
                .await
            }
            ToolStop::Continue => Ok(()),
        }
    }

    /// Runs one tool-side point for one call, reporting the point's answer and whether a chain
    /// was registered **when the point was entered**.
    ///
    /// The latch is taken before the chain runs: whether a hook was there is the only honest
    /// answer to "could this point have waited", and it cannot be read from the registry
    /// afterwards — a hook that times out is paused by its own policy, and a paused or
    /// unregistered hook leaves the registry looking as though the point never had a chain.
    ///
    /// The answer also decides whether the point runs at all. A point the latch found empty is
    /// answered here with the call unchanged instead of being handed to a second registry
    /// read: a registration that landed between the two would otherwise run a chain this call
    /// reports as never visited — no wait counted, the chain's directive lost, and nothing in
    /// the record saying either happened. A hook registered that late takes effect from the
    /// next point or the next group, which is the same rule a registration that lands while a
    /// call is running already follows.
    async fn tool_point_visited(
        &mut self,
        point: HookPoint,
        draft: &ToolCallDraft,
    ) -> Result<(ToolPointOutcome, bool), LoopError> {
        if self
            .runner
            .hooks
            .is_empty_for(&self.identity.session_id, point)
        {
            return Ok((ToolPointOutcome::Continue(draft.clone()), false));
        }
        let outcome = self.tool_point(point, draft).await?;
        Ok((outcome, true))
    }

    /// Runs `Starting` for a call that has crossed the execute barrier.
    ///
    /// `stop: None` means the call may go on to the last extension point
    /// ([`TurnSession::before_execute_gate`]). `stop: Some` means the call was closed here as
    /// never started — nothing ran — and the turn must stop. Arguments are frozen at this
    /// point: the durable `toolCall`, the permission decision and the authorization digest all
    /// already name the call's arguments, so the registry turns a rewrite that would move them
    /// into a typed fault. A directive still applies.
    ///
    /// `entered_chain` says whether this gate could have waited, which is what decides the
    /// exec-point recheck that follows it (see [`GateOutcome`]).
    async fn start_gate(&mut self, call: &StartedCall) -> Result<GateOutcome, LoopError> {
        let (outcome, entered_chain) = self
            .tool_point_visited(HookPoint::Starting, &call.draft)
            .await?;
        match outcome {
            ToolPointOutcome::Continue(_) => Ok(GateOutcome {
                entered_chain,
                stop: None,
            }),
            ToolPointOutcome::Stop(stop) => {
                let summary = unstarted_by_hook(&call.descriptor.name, &stop);
                self.close_unstarted(call, &summary, unstarted_class(&stop))
                    .await?;
                Ok(GateOutcome {
                    entered_chain,
                    stop: Some(stop),
                })
            }
        }
    }

    /// Runs `BeforeExecute` for a call that is about to run its side effect.
    ///
    /// The last extension point: every check, the `Starting` gate and the person's answer (when
    /// the call asked one) are behind it, and `Tool::execute` has not been called. `stop: None`
    /// means the side effect may begin; `stop: Some` means the call was closed here as never
    /// started — the same `close_unstarted` (and therefore the same rewind settlement) a
    /// `Starting` stop uses, so the refusal is `not_started`/paired with
    /// `side_effect_started = false`, the shape `contracts/turn-lifecycle.md` §3.1 already has
    /// for a call closed behind its barrier.
    ///
    /// This point may wait on a host the way `Starting` can, so `entered_chain` is also what
    /// makes the group's recheck pass necessary ([`GateOutcome`]): one chain that ran means
    /// every surviving call of the group is re-asked, because the wait was shared.
    ///
    /// The effective draft the chain hands back is ignored on purpose: arguments are frozen
    /// once they are authorized, and the registry has already turned a `calls` rewrite that
    /// would move them into a typed fault. Only a directive reaches the next request.
    async fn before_execute_gate(&mut self, call: &StartedCall) -> Result<GateOutcome, LoopError> {
        let (outcome, entered_chain) = self
            .tool_point_visited(HookPoint::BeforeExecute, &call.draft)
            .await?;
        match outcome {
            ToolPointOutcome::Continue(_) => Ok(GateOutcome {
                entered_chain,
                stop: None,
            }),
            ToolPointOutcome::Stop(stop) => {
                let summary = unstarted_by_hook(&call.descriptor.name, &stop);
                self.close_unstarted(call, &summary, unstarted_class(&stop))
                    .await?;
                Ok(GateOutcome {
                    entered_chain,
                    stop: Some(stop),
                })
            }
        }
    }

    /// Closes a call the turn stopped before its side effect began.
    ///
    /// One shape for every tool-side stop behind the barrier: `Starting`,
    /// `BeforeExecute` and a sibling a group stop caught before its own gate. The operation
    /// crossed the execute barrier but `Tool::execute` was never called, which is a shape the
    /// record already has a cell for: `started_cooperative` / `not_started` / paired,
    /// quiescent. Nothing about this call is left for the recovery settlement.
    async fn close_unstarted(
        &mut self,
        call: &StartedCall,
        summary: &str,
        class: ErrorClass,
    ) -> Result<(), LoopError> {
        // Before the result: the rewind row and the tool result must describe the same fact,
        // and a settlement failure has to stop the write rather than leave the row unowned.
        settle_unstarted_rewind(
            &call.rewind,
            call.rewind_prepared.as_ref(),
            &call.operation_identity,
            summary,
            class,
        )?;
        let _ = self
            .close_operation(
                &call.operation_identity,
                &call.operation_id,
                Outcome::NotStarted,
                PairState::Paired,
                Some(summary),
                Some(class),
                // The tool never saw the call, so there is no declaration of its own to carry;
                // `false` is the harness's own statement that no side effect began.
                Some(false),
                None,
                None,
                false,
                None,
                None,
                None,
                None,
            )
            .await?;
        Ok(())
    }

    /// Closes a call refused after its permission decision but before the execute barrier.
    async fn close_pre_barrier_refusal(
        &mut self,
        operation_identity: &Identity,
        operation_id: &str,
        summary: &str,
        class: ErrorClass,
    ) -> Result<(), LoopError> {
        let _ = self
            .close_operation(
                operation_identity,
                operation_id,
                Outcome::NotStarted,
                PairState::Paired,
                Some(summary),
                Some(class),
                None,
                None,
                None,
                false,
                None,
                None,
                None,
                None,
            )
            .await?;
        Ok(())
    }

    /// The last questions before a side effect: is this call still allowed, still approved for
    /// these bytes, and still aimed at the target it was approved for?
    ///
    /// One implementation, asked wherever the answer can move. Before the execute barrier it
    /// decides whether the durable `started` transition may be written at all; after each
    /// tool-side point that may wait on a host it decides whether the side effect may actually
    /// begin. It has to be asked more than once because those points may wait, and a policy
    /// save, an approval that expires, or a target that moves during such a wait would
    /// otherwise be judged by what was true before it. Asking it in one place is what keeps the
    /// reads from drifting.
    ///
    /// `Ok(None)` means the call may run. `Ok(Some(refusal))` means it may not, and the caller
    /// closes the operation with those words. A recheck that refuses the call as invalid input
    /// — for example a `cwd` outside the workspace after the reach narrowed — is such a
    /// refusal; any other `Err` is a harness fault: a recheck that cannot answer is not a
    /// "yes".
    #[allow(clippy::too_many_arguments)]
    async fn exec_point_recheck(
        &mut self,
        tool: &dyn pet_kernel::ports::Tool,
        descriptor: &ToolDescriptor,
        prepared: &PreparedCall,
        tool_context: &mut ToolContext,
        facts: &ExecPointFacts,
        operation_id: &str,
    ) -> Result<Option<ExecPointRefusal>, LoopError> {
        // This is the second of the two reads plan D1 asks for: the dispatch read the
        // generation before deciding, and the side effect reads it again before starting, so
        // nothing starts under a policy nobody read and an approval granted a moment ago
        // cannot cover a revocation that landed since.
        let mut at_barrier = self.runner.policy_for_session(&self.identity.session_id);
        // The turn's own tier is the ceiling, exactly as at dispatch: a live widening cannot
        // make the current answer look wider than the snapshot, so it is never mistaken for
        // narrowing when the live value returns to the snapshot tier.
        if at_barrier.exec_tier_rank() > self.snapshot.exec_tier_rank() {
            at_barrier.exec_tier = self.snapshot.exec_tier();
            at_barrier.allow_interpreters = false;
        }
        self.snapshot.limit_rule_relaxations(&mut at_barrier);
        // The second read asks the *reach* question too, and the answer can only narrow: a
        // save that took `host-auto` away while this call waited for its approval must not
        // leave the tool layer's fences open for it. `&&` is not an extra rule — both reads
        // come from `reach_outside_workspace()`, so "the stricter of the two" is one line.
        let mut reach_narrowed = false;
        if tool_context.outside_workspace && !at_barrier.reach_outside_workspace() {
            tool_context.outside_workspace = false;
            reach_narrowed = true;
        }
        let new_ask = at_barrier.permission_ask_tools.contains(&descriptor.name)
            && !facts.ask_tools_at_decision.contains(&descriptor.name);
        let revoked = crate::snapshot::withhold_tool(&at_barrier, descriptor)
            .or_else(|| new_ask.then(|| "the current rule requires fresh approval".to_string()))
            .or_else(|| {
                (facts.relies_on_tool_allow && !at_barrier.allowed_tools.contains(&descriptor.name))
                    .then(|| {
                        "the tool allow that authorized this call is no longer in force".into()
                    })
            });
        if let Some(reason) = revoked {
            return Ok(Some(ExecPointRefusal {
                summary: format!(
                    "{} was revoked before its side effect started: {} took effect in policy \
                     generation {}",
                    descriptor.name, reason, at_barrier.permission_revision
                ),
                audit_policy_revision: Some(at_barrier.permission_revision),
                follow_up_blocked: None,
            }));
        }
        if let Some(refusal) =
            at_barrier.exec_tier_narrowed_refusal(descriptor, prepared, facts.exec_tier_at_decision)
        {
            return Ok(Some(ExecPointRefusal {
                summary: format!("exec-point recheck denied: {}", refusal.message),
                audit_policy_revision: Some(at_barrier.permission_revision),
                follow_up_blocked: None,
            }));
        }
        let auxiliary = match tool.auxiliary_targets(prepared, tool_context) {
            Ok(auxiliary) => auxiliary,
            Err(error) if error.class == ErrorClass::InvalidInput => {
                return Ok(Some(ExecPointRefusal {
                    summary: format!("exec-point recheck refused: {}", error.message),
                    audit_policy_revision: reach_narrowed.then_some(at_barrier.permission_revision),
                    follow_up_blocked: None,
                }));
            }
            Err(error) => {
                return Err(LoopError::Internal(format!(
                    "auxiliary target recheck failed: {}",
                    error.message
                )));
            }
        };
        if auxiliary_paths_changed(&facts.auxiliary_decision, &auxiliary) {
            return Ok(Some(ExecPointRefusal {
                summary: "exec-point recheck denied: the call's auxiliary inputs now resolve to \
                          different targets; a fresh decision is required"
                    .to_string(),
                audit_policy_revision: Some(at_barrier.permission_revision),
                follow_up_blocked: None,
            }));
        }
        if let Some(rules) =
            pet_permission::hard_guard_denial(&at_barrier, descriptor, prepared, &auxiliary)
        {
            return Ok(Some(ExecPointRefusal {
                summary: format!(
                    "exec-point recheck denied: hard guards {} took effect in policy generation {}",
                    rules.join(", "),
                    at_barrier.permission_revision
                ),
                audit_policy_revision: Some(at_barrier.permission_revision),
                follow_up_blocked: None,
            }));
        }
        if !auxiliary.is_empty() {
            let observed = match tool.observe_auxiliary_targets(prepared, tool_context, &auxiliary)
            {
                Ok(observed) => observed,
                Err(error) if error.class == ErrorClass::InvalidInput => {
                    return Ok(Some(ExecPointRefusal {
                        summary: format!("exec-point recheck refused: {}", error.message),
                        audit_policy_revision: reach_narrowed
                            .then_some(at_barrier.permission_revision),
                        follow_up_blocked: None,
                    }));
                }
                Err(error) => {
                    return Err(LoopError::Internal(format!(
                        "auxiliary target observation failed: {}",
                        error.message
                    )));
                }
            };
            if let Some(message) = auxiliary_observation_refusal(&auxiliary, &observed) {
                return Ok(Some(ExecPointRefusal {
                    summary: format!("exec-point recheck denied: {message}"),
                    audit_policy_revision: Some(at_barrier.permission_revision),
                    follow_up_blocked: None,
                }));
            }
            if let Some(message) = auxiliary_version_drift(&facts.auxiliary_observed, &observed) {
                return Ok(Some(ExecPointRefusal {
                    summary: format!("exec-point recheck denied: {message}"),
                    audit_policy_revision: Some(at_barrier.permission_revision),
                    follow_up_blocked: None,
                }));
            }
        }
        let recheck = match tool.recheck(prepared, tool_context) {
            Ok(recheck) => recheck,
            Err(error) if error.class == ErrorClass::InvalidInput => {
                return Ok(Some(ExecPointRefusal {
                    summary: format!("exec-point recheck refused: {}", error.message),
                    audit_policy_revision: reach_narrowed.then_some(at_barrier.permission_revision),
                    follow_up_blocked: None,
                }));
            }
            Err(error) => {
                return Err(LoopError::Internal(format!(
                    "recheck failed: {}",
                    error.message
                )));
            }
        };
        match &facts.approval {
            Some(approval) => match pet_permission::verify_execution(
                approval,
                prepared,
                &recheck,
                &RecheckContext {
                    now: now_rfc3339_millis(),
                    // The generation in force at the side effect, not the one the approval
                    // was granted under: a mismatch is `RevisionChanged`, which is what
                    // "an old approval cannot cover a new revocation" means mechanically.
                    permission_revision: at_barrier.permission_revision,
                    tool_implementation_version: descriptor.implementation_version.clone(),
                },
            ) {
                RecheckVerdict::Proceed => Ok(None),
                RecheckVerdict::Deny {
                    mismatch_class,
                    detail,
                } => {
                    if mismatch_class == MismatchClass::ApprovalExpired {
                        // An expired approval is not a policy denial: the call did not run
                        // and the model may rework it, but the old approval (and the grant
                        // issued from it) cannot authorize the retry.
                        self.runner.revoke_session_grants_for(&descriptor.name);
                        self.operations.mark_approval_expired(operation_id);
                        return Ok(Some(ExecPointRefusal {
                            summary: approval_expired_summary(&descriptor.name, Some(&detail)),
                            audit_policy_revision: None,
                            follow_up_blocked: None,
                        }));
                    }
                    Ok(Some(ExecPointRefusal {
                        summary: format!("exec-point recheck denied: {detail}"),
                        audit_policy_revision: None,
                        // The approval this call carried no longer describes the target it
                        // would write: the human's answer is spent, so a follow-up is not
                        // available for the rest of this turn.
                        follow_up_blocked: Some(format!(
                            "the approved call to run {} no longer matched its target",
                            descriptor.name
                        )),
                    }))
                }
            },
            None if !recheck.matched => {
                let class = recheck
                    .mismatch_class
                    .unwrap_or(MismatchClass::ContentChanged);
                Ok(Some(ExecPointRefusal {
                    summary: format!("exec-point recheck denied: {:?}", class),
                    audit_policy_revision: None,
                    follow_up_blocked: None,
                }))
            }
            None => Ok(None),
        }
    }

    /// Closes a call the exec-point questions refused, in the order the pre-barrier read has
    /// always used: a spent approval stops any follow-up before the result is written, and the
    /// policy-generation audit follows the result.
    async fn settle_exec_point_refusal(
        &mut self,
        refusal: &ExecPointRefusal,
        operation_identity: &Identity,
        operation_id: &str,
        crossed_barrier: bool,
    ) -> Result<(), LoopError> {
        if let Some(note) = &refusal.follow_up_blocked {
            self.follow_up_blocked = Some(note.clone());
        }
        let _ = self
            .close_operation(
                operation_identity,
                operation_id,
                Outcome::NotStarted,
                PairState::Paired,
                Some(&refusal.summary),
                Some(ErrorClass::PermissionDenied),
                // `Some(false)` once the barrier had been crossed: the tool never saw the call,
                // and the result says so instead of leaving a `started` row for the settlement.
                crossed_barrier.then_some(false),
                None,
                None,
                false,
                None,
                None,
                None,
                None,
            )
            .await?;
        if let Some(revision) = refusal.audit_policy_revision {
            self.audit_policy_read(operation_id, revision);
        }
        Ok(())
    }

    /// Asks the exec-point questions again after a point that may have waited: after the
    /// `Starting` hooks, after the person a question was put to, and after the `BeforeExecute`
    /// hooks.
    ///
    /// Only the points that actually entered a chain are rechecked. A gate with no chain
    /// cannot have waited on anything, so it cannot make an earlier answer stale; that is what
    /// keeps a turn with no hooks at exactly the one exec-point read it always made. In a
    /// group the wait is shared, so one chain that ran re-asks every surviving call.
    ///
    /// `true` means the call may run; `false` means it was closed as never started, with the
    /// same words and the same class the pre-barrier read produces.
    async fn refresh_exec_point(&mut self, call: &mut StartedCall) -> Result<bool, LoopError> {
        let refusal = self
            .exec_point_recheck(
                &*call.tool,
                &call.descriptor,
                &call.prepared,
                &mut call.tool_context,
                &call.facts,
                &call.operation_id,
            )
            .await?;
        let Some(refusal) = refusal else {
            return Ok(true);
        };
        // The same rewind obligation as any other call closed behind its barrier: this one
        // may have prepared a document, and leaving it `prepared` would cost an earlier
        // write of the same path its credential.
        settle_unstarted_rewind(
            &call.rewind,
            call.rewind_prepared.as_ref(),
            &call.operation_identity,
            &refusal.summary,
            ErrorClass::PermissionDenied,
        )?;
        self.settle_exec_point_refusal(
            &refusal,
            &call.operation_identity,
            &call.operation_id,
            true,
        )
        .await?;
        Ok(false)
    }

    /// Everything about a call that happens **before** its side effect, up to and including
    /// the execute barrier.
    ///
    /// Split out of [`TurnSession::run_tool_call`] so one reply's independent read-only calls
    /// can share the middle of the call (P1-9). The barrier is the only place a batch may
    /// form: below it, a call's own records are already written and in order; above it,
    /// nothing has happened that a second call could observe.
    ///
    /// `Settled` means the call is finished — it was refused, unknown, unparsable, not
    /// offered, revoked or cancelled — and whatever the model will read about it has already
    /// been recorded. There is no execution to run and no result to write. `Refused` means a
    /// tool-side hook stopped the turn here; the call is settled the same way, and the caller
    /// must write the terminal.
    async fn begin_tool_call(&mut self, draft: &ToolCallDraft) -> Result<CallDispatch, LoopError> {
        // The call as it will run. A tool-side hook may replace the arguments (never the
        // identity), and everything below — validation, the durable `toolCall`, the intent,
        // the permission request and the decision — must describe the same bytes.
        let mut draft = draft.clone();
        // One number per dispatched call, for the whole turn. `draft.call_index` is the
        // index inside *this* model response and restarts at 0 every round, so it can
        // only be used as a tie-breaker, never as the identity of the operation.
        self.operation_seq += 1;
        let operation_seq = self.operation_seq;
        let operation_id = format!("operation:{}-{operation_seq}", self.turn_suffix);
        let request_id = format!("request:perm-{}-{operation_seq}", self.turn_suffix);
        let Some(tool) = self.runner.tools.get(&draft.tool_name) else {
            // An unknown tool is not a side effect risk; record a synthetic
            // result so the model sees the failure and the pair stays closed.
            //
            // No ledger entry: there is no `tool_call`, no intent and no descriptor, so
            // there is no dispatched operation (and no effect class a cancel resolution
            // could state). `pairState: unpaired_synthetic` is how the durable record
            // says exactly that.
            let summary = if crate::snapshot::SCHEDULE_TOOLS.contains(&draft.tool_name.as_str()) {
                "no_host".to_string()
            } else {
                format!("unknown tool {:?}", draft.tool_name)
            };
            self.record_rejected_call(
                &operation_id,
                &draft.tool_name,
                &draft.arguments,
                ErrorClass::InvalidInput,
                summary,
            )
            .await?;
            return Ok(CallDispatch::Settled);
        };
        let descriptor = tool.descriptor();
        // The policy in force **now**, not the one this turn started with. Plan D1 says the
        // dispatch reads the current generation before deciding, and that is these two
        // lines: everything below decides against `current_policy`, and a generation that
        // moved since the turn started is written to the audit trail (`audit_policy_read`).
        let mut current_policy = self.runner.policy_for_session(&self.identity.session_id);
        // A grant that arrived after this turn started must not answer a question the turn
        // was never given the answer to. The turn's own tier is the ceiling: the live policy
        // may be stricter (a revocation, which is immediate) but never more permissive (a
        // widening, which reaches the next turn).
        if current_policy.exec_tier_rank() > self.snapshot.exec_tier_rank() {
            current_policy.exec_tier = self.snapshot.exec_tier();
            current_policy.allow_interpreters = false;
        }
        self.snapshot.limit_rule_relaxations(&mut current_policy);
        let current_revision = current_policy.permission_revision;
        if current_revision != self.snapshot.policy_revision {
            self.audit_policy_read(&operation_id, current_revision);
        }
        // A save that *widened* the policy after this turn started must not pour a new tool
        // into it. The turn's declarations are fixed by its snapshot, so a call to a tool
        // it was never offered is refused here — the in-flight turn is not retroactively
        // expanded. A call to a tool the *current* policy still withholds falls through and
        // is refused by the same evaluation that has always refused it, with the same code.
        let host_write = crate::snapshot::schedule_host_write(&descriptor.name);
        if host_write && self.side_effect_unknown {
            self.record_rejected_call(
                &operation_id,
                &draft.tool_name,
                &draft.arguments,
                ErrorClass::PermissionDenied,
                "outcome_unknown: schedule writes are blocked pending verification".into(),
            )
            .await?;
            return Ok(CallDispatch::Settled);
        }
        let host_withheld =
            host_write && crate::snapshot::withhold_tool(&current_policy, &descriptor).is_some();
        if host_withheld
            || (!self.snapshot.offers(&draft.tool_name)
                && current_policy.withhold_reason(&descriptor).is_none())
        {
            let summary = format!(
                "{} was not offered by this turn's snapshot, so a later widening does not \
                 reach it",
                draft.tool_name
            );
            self.record_rejected_call(
                &operation_id,
                &draft.tool_name,
                &draft.arguments,
                ErrorClass::PermissionDenied,
                summary,
            )
            .await?;
            return Ok(CallDispatch::Settled);
        }
        // Validating: the last point before the tool reads the arguments, and the one tool
        // point whose rewrite can still change what runs. `prepare` below sees the rewritten
        // call, and a rewrite that its own schema rejects is refused exactly like any other
        // call with bad arguments — the same shape a `ToolBatchStarting` rewrite already had.
        match self.tool_point(HookPoint::Validating, &draft).await? {
            ToolPointOutcome::Continue(effective) => draft = effective,
            ToolPointOutcome::Stop(stop) => {
                self.record_stopped_call(&operation_id, &draft, &stop)
                    .await?;
                return Ok(CallDispatch::Refused(stop));
            }
        }
        // The reach the tools will use is projected from the **clamped** policy above, not
        // from the frozen one this turn started with: a revocation that landed since must
        // close the fence for this call, the same way it takes a tool away from it.
        let mut tool_context = self.tool_context(&operation_id, &current_policy);
        let Some((mut prepared, mut auxiliary_targets)) = self
            .prepare_call(&*tool, &draft, &tool_context, &operation_id)
            .await?
        else {
            return Ok(CallDispatch::Settled);
        };
        // Permitting: the gate at the permission decision. It runs before the call's intent,
        // its `toolCall` and the decision are written, so a rewrite is still recordable: the
        // rewritten arguments are validated again, and it is *that* call the record and the
        // decision describe. The rewrite cannot change the call's identity — the registry
        // refuses one that would — so `tool` above is still the right tool.
        match self.tool_point(HookPoint::Permitting, &draft).await? {
            ToolPointOutcome::Continue(effective) => {
                if effective.arguments != draft.arguments {
                    draft = effective;
                    let Some((rewritten, rewritten_auxiliary)) = self
                        .prepare_call(&*tool, &draft, &tool_context, &operation_id)
                        .await?
                    else {
                        return Ok(CallDispatch::Settled);
                    };
                    prepared = rewritten;
                    auxiliary_targets = rewritten_auxiliary;
                }
            }
            ToolPointOutcome::Stop(stop) => {
                self.record_stopped_call(&operation_id, &draft, &stop)
                    .await?;
                return Ok(CallDispatch::Refused(stop));
            }
        }
        let operation_identity = self.identity.clone().with_operation(&operation_id);

        // The claim on the arguments blob ends with the `tool_call` event below, which is the
        // record that names the digest.
        let arguments_put = self
            .store()
            .put_blob_owned(draft.arguments.to_string().as_bytes())?;
        let arguments_ref = arguments_put.reference().clone();
        // tool_call + intent in one transaction: the intent exists before any
        // authorization is asked for, and both become visible together.
        let call_payload = serde_json::to_value(ToolCallPayload {
            operation_id: operation_id.clone(),
            tool_name: descriptor.name.clone(),
            tool_implementation_version: descriptor.implementation_version.clone(),
            arguments_digest: prepared.arguments_digest.clone(),
            arguments_ref: Some(arguments_ref),
            effect_class: descriptor.effect_class,
            declared_read_only: Some(descriptor.read_only),
            declared_concurrent_safe: Some(descriptor.concurrent_safe),
            timeout_ms: Some(descriptor.timeout_ms),
            max_output_bytes: Some(descriptor.max_output_bytes),
            // Resolved by the tool's own `prepare` (against the workspace, before
            // authorization); `None` for tools that do not run a process.
            effective_cwd: prepared.exec.as_ref().and_then(|exec| exec.cwd.clone()),
            target: prepared.target.clone(),
        })
        .expect("payload serializes");
        let intent_payload = serde_json::to_value(OperationTransitionPayload {
            operation_id: operation_id.clone(),
            from_state: OperationState::None,
            to_state: OperationState::Intent,
            intent_digest: Some(prepared.arguments_digest.clone()),
            authorization_digest: None,
            authorization_ref: None,
            reconcile: None,
        })
        .expect("payload serializes");
        self.emit_batch(vec![
            (Category::ToolCall, operation_identity.clone(), call_payload),
            (
                Category::OperationTransition,
                operation_identity.clone(),
                intent_payload,
            ),
        ])
        .await?;
        // The `tool_call` event is durable, so it — not this claim — keeps the arguments bytes
        // readable from here on.
        arguments_put.adopt();
        // The operation is dispatched: it is on the record from here on, so a cancel
        // that lands later resolves it instead of forgetting it.
        let retry_key = exec_retry_key(
            &descriptor.name,
            &prepared.arguments,
            prepared.exec.as_ref().and_then(|exec| exec.cwd.as_deref()),
        );
        self.operations.dispatch(
            &operation_id,
            &descriptor.name,
            descriptor.effect_class,
            retry_key,
        );

        // Permission evaluation happens after the intent is durable, and against the policy
        // that is in force now: a save that revoked a capability must refuse this call even
        // though the turn's snapshot was taken when it was still allowed.
        let permission_request = PermissionRequest {
            identity: operation_identity.clone(),
            request_id: request_id.clone(),
            descriptor: descriptor.clone(),
            prepared: prepared.clone(),
            permission_revision: current_revision,
            interactive: self.runner.config.interactive,
            ui_available: self.runner.config.ui_available,
            mode: self.runner.config.mode,
        };
        // What this conversation has already been told "yes" to, read once so the decision
        // and the record describe the same set of standing grants. Read **per session**:
        // the ledger is per runner, and one runner serves every conversation of a
        // connection, so the union would let an answer given in one window satisfy a card
        // another window never showed.
        let standing_grants = self
            .runner
            .session_grants_for(&operation_identity.session_id);
        let evaluated = pet_permission::evaluate_with_auxiliary(
            &EvaluationInputs {
                request: &permission_request,
                config: &current_policy,
                grants: &standing_grants,
                approval: None,
                session_revocation_epoch: 0,
            },
            &auxiliary_targets,
        );
        // `config_allow` also records tier and endpoint answers to a hard-guard ask.
        // Only a layer-B policy allow with no independent waiver depends on this list.
        let relies_on_tool_allow = evaluated.decision == Decision::Allow
            && evaluated.rule_source == pet_kernel::event::RuleSource::PolicyConfig
            && evaluated.hard_guard.verdict == Decision::Allow
            && permission_request.mode != PermissionMode::Yolo;
        let mut approval_record: Option<ApprovalRecord> = None;
        let mut decision = evaluated.decision;
        let mut approval_expired = false;
        if decision == Decision::Ask {
            let expires_at = in_millis(self.runner.config.approval_timeout_ms());
            let request = ApprovalRequest {
                identity: operation_identity.clone(),
                request_id: request_id.clone(),
                operation_id: operation_id.clone(),
                approval_revision: self.runner.policy.permission_revision.max(1),
                expires_at: expires_at.clone(),
                target_digest: prepared.arguments_digest.clone(),
                summary: format!(
                    "{} on {}",
                    descriptor.name,
                    prepared
                        .observation
                        .as_ref()
                        .map(|observation| observation.normalized.clone())
                        .unwrap_or_else(|| "<unknown target>".to_string())
                ),
                notification_id: format!("notification:{}-{operation_seq}", self.turn_suffix),
                tool_name: descriptor.name.clone(),
                delegation: None,
                normalized_target: prepared
                    .observation
                    .as_ref()
                    .map(|observation| observation.normalized.clone())
                    .unwrap_or_default(),
            };
            let waiting_since = Instant::now();
            let reply = tokio::select! {
                reply = self.control.approvals.request(request) => reply,
                _ = self.control.cancel.cancelled() => ApprovalReply { reason:None,responder_connection_id:None, decision: ApprovalDecision::Cancelled,
                    responded_at: now_rfc3339_millis(),
                    responded_by: RespondedBy::Policy,
                },
            };
            self.approval_wait_ms += waiting_since.elapsed().as_millis() as u64;
            if reply.responder_connection_id.is_some() || reply.reason.is_some() {
                let identity = operation_identity.clone();
                self.emit(Category::Branch,&identity,json!({"kind":"approval_route_result","requestId":request_id,"responderConnectionId":reply.responder_connection_id,"reason":reply.reason})).await?;
            }

            match reply.decision {
                ApprovalDecision::Allow => {
                    let record = ApprovalRecord {
                        approval_id: format!("approval:{}-{operation_seq}", self.turn_suffix),
                        request_id: request_id.clone(),
                        allow: true,
                        responded_at: reply.responded_at.clone(),
                        expires_at,
                        arguments_digest: prepared.arguments_digest.clone(),
                        target_version: prepared
                            .observation
                            .as_ref()
                            .and_then(|observation| observation.version.clone()),
                        tool_implementation_version: descriptor.implementation_version.clone(),
                        permission_revision: current_revision,
                        approval_scope: "once".to_string(),
                    };
                    let re_evaluated = pet_permission::evaluate_with_auxiliary(
                        &EvaluationInputs {
                            request: &permission_request,
                            config: &current_policy,
                            grants: &standing_grants,
                            approval: Some(&record),
                            session_revocation_epoch: 0,
                        },
                        &auxiliary_targets,
                    );
                    // A granted approval is the answer to the ask, not a change of the
                    // decision: the intersection table keeps `H=ask, C=allow → ask`
                    // (permission.md §4.2), so the record must still say "a human was
                    // asked". What the approval does is open the execution point
                    // (P50) — the exec-point recheck below is what decides whether the
                    // approved operation may actually run. Treating the post-approval
                    // ask as a denial threw the human's answer away and made every
                    // hard-guard ask permanently unanswerable.
                    if re_evaluated.decision == Decision::Deny {
                        // The re-evaluation is not just bookkeeping: a revision change or
                        // a policy edit between the ask and the answer lands here.
                        decision = Decision::Deny;
                    } else if evaluated.hard_guard.verdict != Decision::Ask {
                        // F4: the answer outlives the call, to the extent the card said —
                        // one tool, one target, one policy generation, for as long as the
                        // loop's TTL allows (permission.md P14). This is what turns "the
                        // same write, again" from a second card into no card at all.
                        //
                        // A **hard-guard** ask is deliberately excluded: those asks are the
                        // guards saying "look at this", and the answer to one of them
                        // belongs to that call (a sensitive path, a private address, an
                        // opaque command shape). Reusing it would be the widening
                        // `permission.md` §4.2 forbids, even though the intersection would
                        // still refuse to execute: the *next* identical call must ask
                        // again. `evaluated.hard_guard.verdict` is read from the decision
                        // the human actually answered, not from the re-evaluation.
                        if let Some(grant) = pet_permission::SessionGrant::for_approved_call(
                            &permission_request,
                            &current_policy,
                            0,
                        ) {
                            self.runner.issue_session_grant(grant);
                        }
                    }
                    approval_record = Some(record.clone());
                    self.emit(
                        Category::PermissionDecision,
                        &operation_identity,
                        self.decision_payload(&request_id, &re_evaluated, Some(record.to_block())),
                    )
                    .await?;
                }
                other => {
                    let block = ApprovalRecord {
                        approval_id: format!("approval:{}-{operation_seq}", self.turn_suffix),
                        request_id: request_id.clone(),
                        allow: false,
                        responded_at: reply.responded_at.clone(),
                        expires_at,
                        arguments_digest: prepared.arguments_digest.clone(),
                        target_version: None,
                        tool_implementation_version: descriptor.implementation_version.clone(),
                        permission_revision: current_revision,
                        approval_scope: "once".to_string(),
                    };
                    let kind = match other {
                        ApprovalDecision::Expired => ApprovalResponseKind::Expired,
                        ApprovalDecision::Cancelled => ApprovalResponseKind::Cancelled,
                        _ => ApprovalResponseKind::Denied,
                    };
                    let approval_block = pet_kernel::ApprovalBlock {
                        approval_id: block.approval_id.clone(),
                        response_kind: kind,
                        responded_by: reply.responded_by,
                        responded_at: block.responded_at.clone(),
                        expires_at: Some(block.expires_at.clone()),
                        approval_scope: Some(block.approval_scope.clone()),
                        permission_revision: block.permission_revision,
                    };
                    if kind == ApprovalResponseKind::Expired {
                        // Expiry is the clock, not a refusal: the call still does not run
                        // and the model may rework the step, but the expired approval cannot
                        // be reused and a retry must ask again.
                        approval_expired = true;
                    } else {
                        decision = Decision::Deny;
                        // A human (or the clock that stands in for one) refused this call.
                        // That answer is for this turn: a verification follow-up would ask
                        // the model to keep working, and could only get around the refusal.
                        self.follow_up_blocked = Some(format!(
                            "a human answered {:?} to the request to run {}",
                            kind, descriptor.name
                        ));
                        // F4's other half, "取消授权立即使未启动操作失效": an explicit "no"
                        // from a person to this tool withdraws the standing answers this
                        // session had given to it, so the next call to it asks instead of
                        // riding the older approval. Only this tool's grants go — refusing
                        // to run one program is not a statement about writing a file — and
                        // only a *person's* refusal counts: an expired card, a cancelled turn
                        // and a quota refusal are all "nobody said no", and none of them takes
                        // an authorization away.
                        if kind == ApprovalResponseKind::Denied
                            && reply.responded_by == RespondedBy::User
                        {
                            self.runner.revoke_session_grants_for(&descriptor.name);
                        }
                    }
                    self.emit(
                        Category::PermissionDecision,
                        &operation_identity,
                        self.decision_payload(&request_id, &evaluated, Some(approval_block)),
                    )
                    .await?;
                }
            }
        } else {
            self.emit(
                Category::PermissionDecision,
                &operation_identity,
                self.decision_payload(&request_id, &evaluated, None),
            )
            .await?;
        }

        // Two ways to be allowed to enter the execution point: the layers agreed
        // (`allow`), or a human answered the ask (`ask` + a granted approval, P50). The
        // exec-point recheck below still has to pass either way.
        let answered_ask = decision == Decision::Ask && approval_record.is_some();
        if decision != Decision::Allow && !answered_ask {
            // A refusal has to say *why* in words the user can act on, and for plan mode
            // the generic sentence is not enough: "Deny by policy (HardGuardDeny)" reads
            // like a malfunction rather than the promise the user is holding us to
            // (`H0-W75-G5-LEGACY-14` §3.1). The rule id stays in the record either way;
            // this only makes the visible line name plan mode and the way out.
            let summary = if approval_expired {
                approval_expired_summary(&descriptor.name, None)
            } else if evaluated
                .hard_guard
                .rule_ids
                .iter()
                .any(|rule| rule == "HG-PLAN-READONLY")
            {
                "plan mode refused this call: nothing is written and no process is started \
                 until the plan is approved (HG-PLAN-READONLY); no side effect was started"
                    .to_string()
            } else {
                let hint = if descriptor.name == "exec.run"
                    && matches!(
                        evaluated.decision_reason,
                        DecisionReason::NoninteractiveDefaultDeny
                    ) {
                    ". This command needs approval, and a non-interactive run with nobody to \
                     answer cannot approve it; if this run allows interpreters, write the \
                     script into the workspace first and then have exec.run run that script \
                     file (this does not guarantee the script will be allowed)"
                } else {
                    ""
                };
                format!(
                    "{:?} by policy ({:?}); no side effect was started{hint}",
                    evaluated.decision, evaluated.decision_reason
                )
            };
            let _ = self
                .close_operation(
                    &operation_identity,
                    &operation_id,
                    Outcome::NotStarted,
                    PairState::Paired,
                    Some(&summary),
                    Some(ErrorClass::PermissionDenied),
                    None,
                    None,
                    None,
                    false,
                    None,
                    None,
                    None,
                    None,
                )
                .await?;
            if approval_expired {
                self.operations.mark_approval_expired(&operation_id);
            }
            return Ok(CallDispatch::Settled);
        }

        // What authorized this call: the decision-time tier and ask list are the baseline a
        // later narrowing or new ask is measured against.
        let ask_tools_at_decision = current_policy.permission_ask_tools.clone();
        let exec_tier_at_decision = current_policy.exec_tier_now();
        // Re-read the live policy after any approval wait before observing or reading an
        // auxiliary input. A revocation, a new ask, a tier narrowing or a scope/hard-guard
        // change that landed while the answer was pending must refuse with zero reads.
        let mut current_policy = self.runner.policy_for_session(&self.identity.session_id);
        if current_policy.exec_tier_rank() > self.snapshot.exec_tier_rank() {
            current_policy.exec_tier = self.snapshot.exec_tier();
            current_policy.allow_interpreters = false;
        }
        self.snapshot.limit_rule_relaxations(&mut current_policy);
        if tool_context.outside_workspace && !current_policy.reach_outside_workspace() {
            tool_context.outside_workspace = false;
        }
        tool_context.permission_revision = current_policy.permission_revision;
        let live_new_ask = current_policy
            .permission_ask_tools
            .contains(&descriptor.name)
            && !ask_tools_at_decision.contains(&descriptor.name);
        let live_revoked = crate::snapshot::withhold_tool(&current_policy, &descriptor)
            .or_else(|| {
                live_new_ask.then(|| "the current rule requires fresh approval".to_string())
            })
            .or_else(|| {
                (relies_on_tool_allow && !current_policy.allowed_tools.contains(&descriptor.name))
                    .then(|| {
                        "the tool allow that authorized this call is no longer in force".to_string()
                    })
            });
        if let Some(reason) = live_revoked {
            let summary = format!(
                "{} was revoked before its auxiliary inputs were observed: {} took effect in \
                 policy generation {}",
                descriptor.name, reason, current_policy.permission_revision
            );
            self.close_pre_barrier_refusal(
                &operation_identity,
                &operation_id,
                &summary,
                ErrorClass::PermissionDenied,
            )
            .await?;
            self.audit_policy_read(&operation_id, current_policy.permission_revision);
            return Ok(CallDispatch::Settled);
        }
        if let Some(refusal) =
            current_policy.exec_tier_narrowed_refusal(&descriptor, &prepared, exec_tier_at_decision)
        {
            let summary = format!("exec-point recheck denied: {}", refusal.message);
            self.close_pre_barrier_refusal(
                &operation_identity,
                &operation_id,
                &summary,
                ErrorClass::PermissionDenied,
            )
            .await?;
            self.audit_policy_read(&operation_id, current_policy.permission_revision);
            return Ok(CallDispatch::Settled);
        }
        if let Some(record) = &approval_record {
            if record.permission_revision != current_policy.permission_revision {
                let summary = format!(
                    "{} was revoked before its auxiliary inputs were observed: the approval was \
                     granted under policy generation {} but the live policy now states generation \
                     {}",
                    descriptor.name, record.permission_revision, current_policy.permission_revision
                );
                self.close_pre_barrier_refusal(
                    &operation_identity,
                    &operation_id,
                    &summary,
                    ErrorClass::PermissionDenied,
                )
                .await?;
                self.audit_policy_read(&operation_id, current_policy.permission_revision);
                return Ok(CallDispatch::Settled);
            }
        }

        // The permission decision admitted the call; only now may its auxiliary targets be
        // observed (reading bytes to anchor a version). Re-resolve the paths first: a symlink
        // retargeted while an approval waited must not be read, and a target that now lands
        // under a hard guard is refused before any observation.
        let current_auxiliary = match tool.auxiliary_targets(&prepared, &tool_context) {
            Ok(current) => current,
            Err(error) => {
                let summary = format!(
                    "auxiliary target could not be re-resolved before execution: {}",
                    error.message
                );
                self.close_pre_barrier_refusal(
                    &operation_identity,
                    &operation_id,
                    &summary,
                    ErrorClass::PermissionDenied,
                )
                .await?;
                return Ok(CallDispatch::Settled);
            }
        };
        if auxiliary_paths_changed(&auxiliary_targets, &current_auxiliary) {
            let summary = "an auxiliary target changed between the permission decision and the \
                           execution point; a fresh decision is required"
                .to_string();
            self.close_pre_barrier_refusal(
                &operation_identity,
                &operation_id,
                &summary,
                ErrorClass::PermissionDenied,
            )
            .await?;
            return Ok(CallDispatch::Settled);
        }
        if let Some(rules) = pet_permission::hard_guard_denial(
            &current_policy,
            &descriptor,
            &prepared,
            &current_auxiliary,
        ) {
            let summary = format!(
                "auxiliary target denied by hard guards {}; no side effect was started",
                rules.join(", ")
            );
            self.close_pre_barrier_refusal(
                &operation_identity,
                &operation_id,
                &summary,
                ErrorClass::PermissionDenied,
            )
            .await?;
            return Ok(CallDispatch::Settled);
        }
        let auxiliary_observed = if current_auxiliary.is_empty() {
            Vec::new()
        } else {
            match tool.observe_auxiliary_targets(&prepared, &tool_context, &auxiliary_targets) {
                Ok(observed) => observed,
                Err(error) => {
                    let summary = format!(
                        "auxiliary target could not be observed before execution: {}",
                        error.message
                    );
                    self.close_pre_barrier_refusal(
                        &operation_identity,
                        &operation_id,
                        &summary,
                        ErrorClass::PermissionDenied,
                    )
                    .await?;
                    return Ok(CallDispatch::Settled);
                }
            }
        };
        if let Some(message) =
            auxiliary_observation_refusal(&current_auxiliary, &auxiliary_observed)
        {
            self.close_pre_barrier_refusal(
                &operation_identity,
                &operation_id,
                &message,
                ErrorClass::PermissionDenied,
            )
            .await?;
            return Ok(CallDispatch::Settled);
        }
        // The facts the exec-point questions are answered on. They travel into
        // [`StartedCall`] so the same questions can be asked again after each gate that may
        // wait on a host (`Starting`, then `BeforeExecute`) while any of these answers can
        // move.
        let facts = ExecPointFacts {
            ask_tools_at_decision,
            relies_on_tool_allow,
            approval: approval_record,
            exec_tier_at_decision,
            auxiliary_decision: current_auxiliary,
            auxiliary_observed,
        };

        let rewind = self.runner.rewind.clone();
        // The question this call may carry is asked **after** `Starting` has let it through
        // (`ask_person_for_started`), on both dispatch branches below: a hook that refuses the
        // call at that gate must not have put a card in front of a person first.
        // `BeforeExecute` comes after the answer, so its refusal is the one case where a card
        // was shown for a call that then did not run.
        let rewind_prepared = if let Some(service) = &rewind {
            let result = tool
                .rewind_targets(&prepared, &tool_context)
                .map_err(|error| error.message)
                .and_then(|targets| {
                    if targets.is_empty() {
                        Ok(None)
                    } else {
                        service.prepare(&operation_identity, &targets).map(Some)
                    }
                });
            match result {
                Ok(document) => document,
                Err(error) => {
                    let summary = format!("rewind snapshot failed; operation not started: {error}");
                    let _ = self
                        .close_operation(
                            &operation_identity,
                            &operation_id,
                            Outcome::NotStarted,
                            PairState::Paired,
                            Some(&summary),
                            Some(ErrorClass::ExternalError),
                            None,
                            None,
                            None,
                            false,
                            None,
                            None,
                            None,
                            None,
                        )
                        .await?;
                    return Ok(CallDispatch::Settled);
                }
            }
        } else {
            None
        };
        if self.control.cancel.is_cancelled() {
            let summary = "cancelled before execute barrier";
            // The snapshot may already be on the record: `rewind.prepare` ran above, so a
            // cancellation that lands here owns a `prepared` row exactly as a cross-barrier
            // stop does, and it is settled the same way before the result is written.
            settle_unstarted_rewind(
                &rewind,
                rewind_prepared.as_ref(),
                &operation_identity,
                summary,
                ErrorClass::Cancelled,
            )?;
            let _ = self
                .close_operation(
                    &operation_identity,
                    &operation_id,
                    Outcome::NotStarted,
                    PairState::Paired,
                    Some(summary),
                    Some(ErrorClass::Cancelled),
                    None,
                    None,
                    None,
                    false,
                    None,
                    None,
                    None,
                    None,
                )
                .await?;
            return Ok(CallDispatch::Settled);
        }

        // Exec-point recheck before the barrier: a target that moved between
        // approval and execution must not be written — and neither may a capability that was
        // revoked after the decision was taken. `exec_point_recheck` is the one implementation
        // of that question; the side effect asks it again after every gate that may wait
        // (`refresh_exec_point`), because `Starting` and `BeforeExecute` may both wait on a
        // host.
        if let Some(refusal) = self
            .exec_point_recheck(
                &*tool,
                &descriptor,
                &prepared,
                &mut tool_context,
                &facts,
                &operation_id,
            )
            .await?
        {
            // The snapshot was taken before this read, so a refusal here owes the same
            // settlement a refusal behind the barrier does; the call itself is still
            // `not_started` with no `started` row to rewind.
            settle_unstarted_rewind(
                &rewind,
                rewind_prepared.as_ref(),
                &operation_identity,
                &refusal.summary,
                ErrorClass::PermissionDenied,
            )?;
            self.settle_exec_point_refusal(&refusal, &operation_identity, &operation_id, false)
                .await?;
            return Ok(CallDispatch::Settled);
        }

        // authorized -> started, published *before* the side effect. This is the
        // execute barrier: a crash from here on is reconciled, not re-run.
        let authorization_digest = payload_digest(&serde_json::json!({
            "decision": "allow",
            "operationId": operation_id,
            "argumentsDigest": prepared.arguments_digest,
        }))
        .map_err(|error| LoopError::Internal(error.to_string()))?;
        self.emit_batch(vec![
            (
                Category::OperationTransition,
                operation_identity.clone(),
                serde_json::to_value(OperationTransitionPayload {
                    operation_id: operation_id.clone(),
                    from_state: OperationState::Intent,
                    to_state: OperationState::Authorized,
                    intent_digest: Some(prepared.arguments_digest.clone()),
                    authorization_digest: Some(authorization_digest),
                    authorization_ref: Some(request_id.clone()),
                    reconcile: None,
                })
                .expect("payload serializes"),
            ),
            (
                Category::OperationTransition,
                operation_identity.clone(),
                serde_json::to_value(OperationTransitionPayload {
                    operation_id: operation_id.clone(),
                    from_state: OperationState::Authorized,
                    to_state: OperationState::Started,
                    intent_digest: None,
                    authorization_digest: None,
                    authorization_ref: Some(request_id.clone()),
                    reconcile: None,
                })
                .expect("payload serializes"),
            ),
        ])
        .await?;
        self.store().set_operation_state(
            &operation_identity,
            &operation_id,
            OperationState::Started,
            None,
        )?;
        self.operations.crossed_execute_barrier(&operation_id);
        // The one window a real kill can land **inside** tool execution: the operation is on
        // the record as started and no result exists yet (`contracts/turn-lifecycle.md`
        // §3.1 tool state D). A seam here is what lets a test prove the recovery reads a
        // crash it did not manufacture (`pet-harness/tests/l2_kill_during_execute.rs`).
        pet_kernel::failpoint::hit(pet_kernel::failpoint::EXECUTE_AFTER_STARTED);

        Ok(CallDispatch::Started(Box::new(StartedCall {
            tool,
            descriptor,
            draft,
            prepared,
            request_id,
            tool_context,
            operation_id,
            operation_identity,
            rewind,
            rewind_prepared,
            review_workspace_before: Vec::new(),
            review_tracking_overflow: false,
            facts,
        })))
    }

    /// Writes the result of one call whose side effect has run.
    ///
    /// Takes the execution as a value: in a batch it was produced by a future that ran while
    /// this session was writing somebody else's records, so nothing here may assume it is the
    /// most recent thing any tool did. Everything this half needs travels in [`StartedCall`].
    ///
    /// `subscriptions` is the group's answer, taken before its first result was written: which
    /// registrations each result point may reach, and whether keeping a value is worth
    /// anything. Neither subscription keeps anything: the execution is dropped exactly where it
    /// always was, the payload the close built is dropped with it, and the call site delivers
    /// nothing. With a subscription the value travels back whole — the tool's own return for
    /// `AfterExecute`, the typed payload and row state for `Observe` — together with the
    /// snapshot that admitted it, so delivery cannot reach a handler registered later.
    async fn finish_tool_call(
        &mut self,
        started: StartedCall,
        execution: ToolExecution,
        subscriptions: ResultSubscriptions,
    ) -> Result<FinishReceipt, LoopError> {
        let StartedCall {
            descriptor,
            prepared,
            operation_id,
            operation_identity,
            rewind,
            rewind_prepared,
            review_workspace_before,
            review_tracking_overflow,
            ..
        } = started;
        // The one seam that sits **after** the side effect: `execution` is here, whatever the
        // tool did to the outside world has already happened, and not one record of it exists
        // yet (`pet-harness/tests/l2_kill_after_effect.rs`). It is armed at the top of this
        // function rather than next to `close_operation` below so that "nothing about this
        // execution is on the record" is a property of the window and not an accident of how
        // far down the function the seam happened to be placed — the blob of the tool's output
        // is written by this half too.
        //
        // This is the single funnel for both the serial call and the batched one
        // (`run_tool_call` and `run_tool_batch` both end up here), which is why the seam can be
        // one line: a copy in each execute site would be two answers to "has the effect
        // landed", and the batch path would silently lose its seam.
        pet_kernel::failpoint::hit(pet_kernel::failpoint::EXECUTE_AFTER_EFFECT);
        // Fed before anything else reads the execution: the ledger's answer decides
        // whether this turn continues at the top of the next round, so a step that pushes
        // a ceiling must be recorded before that round starts.
        self.note_progress(
            &descriptor,
            &prepared,
            &execution,
            &review_workspace_before,
            review_tracking_overflow,
        );
        if let (Some(service), Some(document)) = (&rewind, rewind_prepared) {
            settle_rewind(service, &operation_identity, document, &execution)?;
        }
        // Recorded from the harness's own read, not from what the tool or the model said
        // it wrote: an artifacts pass is only worth anything if the expectation it is
        // measured against is one this process established. Skipped entirely for a command
        // check, whose turn has no use for it and whose path must stay exactly as it was.
        if self.verification_is_artifacts() {
            self.record_turn_artifact(&descriptor, &prepared, &execution);
            self.record_execution_artifacts(&execution);
        }
        let pair_state = if matches!(execution.outcome, Outcome::OutcomeUnknown) {
            self.side_effect_unknown = true;
            PairState::AuditOnly
        } else {
            PairState::Paired
        };
        // A tool that read a picture stated the facts instead of the bytes (B12/F14). They
        // are collected once, here, where every execution already passes: the next request
        // is the first one allowed to carry them, and the result record below carries the
        // two digests so they can be checked after the turn is over. Only a result the
        // normal history may replay can contribute media; an audit-only or unknown result
        // is excluded from history and must not feed the model a picture either.
        let media_facts = if result_is_model_visible(execution.outcome, pair_state) {
            self.collect_read_media(&operation_id, &execution)
        } else {
            Vec::new()
        };
        // The media bytes are only kept in memory here. They become durable when, and only
        // when, admission decides to project that picture into a request; a refused picture
        // leaves no replayable bytes behind.
        if !execution.execution_quiescent {
            self.execution_quiescent = false;
        }
        // The bytes the tool recorded, landed once: above or below the inline budget the
        // blob is the durable copy, because `truncated` describes the *answer* the model
        // got, not the capture. The claim ends with the result record below, which is what
        // names the digest.
        let mut output_put = match &execution.output {
            Some(bytes) => Some(self.store().put_blob_owned(bytes)?),
            None => None,
        };
        // The per-file summary, folded out of the scan the tool already made — not read
        // again from the tree. It is computed for every execution whose effect class can
        // change the workspace, whatever verification the turn declared: whether a goal
        // judges the file is a separate decision, but the durable record of what an
        // execution wrote does not depend on how it will be judged (W41 phase 1).
        let durable_artifacts =
            durable_artifact_summary(descriptor.effect_class, execution.details.as_ref());
        let plan_update = if descriptor.name == PLAN_TOOL && execution.outcome == Outcome::Succeeded
        {
            match self.plan_revision_for(&execution, &prepared.arguments, &operation_identity) {
                Ok(update) => Some(update),
                Err(error) => {
                    return Err(LoopError::Internal(format!(
                        "plan revision could not be derived from durable history: {error}"
                    )));
                }
            }
        } else {
            None
        };
        // The revision is a fact this half adds to the *record*, not one it may add to the
        // tool's return: `execution` is the value `AfterExecute` is handed, and a tool told
        // what it wrote is no longer the tool's return. So the rewrite lives entirely in
        // commit-layer locals — the snapshot parsed here, the bytes it serializes and the
        // blob those bytes land in — and `execution` is left exactly as it came back. The
        // snapshot is the effective plan (checks kept when the call omitted them), so the
        // stored bytes, revision digest, live block and compaction all read one statement.
        if let Some((revision, plan)) = &plan_update {
            self.fish_review.note_plan(plan, revision.revision);
            let mut snapshot = plan.to_value();
            let (bytes, revision_value) = rewrite_plan_update_snapshot(&mut snapshot, revision)?;
            // The revision-bearing snapshot replaces the tool's own upload: once it exists no
            // record names the bytes uploaded above, so assigning here ends that claim instead of
            // pinning them for the rest of the turn. One claim on one digest either way.
            output_put = Some(self.store().put_blob_owned(&bytes)?);
            self.last_plan_revision = Some(revision_value);
        }
        // The plan is the fact a cut may not paraphrase, and this is where it becomes one: the
        // block lands in the same batch as the revision it states, so the next request is
        // assembled from the plan the log holds rather than from a summary of it.
        self.last_plan_block = match &plan_update {
            Some((revision, plan)) => self.plan_live_block(plan, revision, &self.identity)?,
            None => None,
        };
        // The effective plan's own summary (checks preserved when the call omitted them) is
        // what the record states; the tool's own return stays untouched for hooks.
        let plan_summary = plan_update.as_ref().map(|(_, plan)| plan.summary());
        // The environment line the next request states is taken from the workspace, so a
        // call that could have changed the workspace makes it stale. Only those calls do:
        // a read-only round leaves the probe result valid, and re-probing it would buy a
        // subprocess and a changed line for a state that did not move.
        if descriptor.effect_class.can_change_workspace() {
            self.environment_stale = true;
        }
        let committed = self
            .close_operation(
                &operation_identity,
                &operation_id,
                execution.outcome,
                pair_state,
                plan_summary.as_deref().or(Some(execution.summary.as_str())),
                execution.error_class,
                Some(execution.side_effect_started),
                execution.exit_code,
                output_put,
                execution.outcome == Outcome::OutcomeUnknown,
                Some(execution.execution_quiescent),
                Some(execution.truncated),
                if media_facts.is_empty() {
                    None
                } else {
                    Some(media_facts.as_slice())
                },
                durable_artifacts.as_ref(),
            )
            .await?;
        if let Some((_, plan)) = &plan_update {
            self.progress.note_plan_update(plan);
        }
        // Only a subscribed point keeps its half, and it keeps the very values this half built:
        // the execution the tool returned for `AfterExecute`, the payload the record carries and
        // the row state the projection set for `Observe`. The snapshots travel beside them: the
        // call site delivers them once the whole group is written down.
        Ok(FinishReceipt {
            after_execute: subscriptions
                .after_execute
                .wants_result()
                .then(|| ExecutedCall {
                    operation_id,
                    tool_name: descriptor.name.clone(),
                    execution,
                }),
            observe: subscriptions.observe.wants_result().then_some(committed),
            subscriptions,
        })
    }

    /// Runs one delivery-time proposal draft and judges **its own** outcome from the ledger
    /// slice this call added (plus any pre-operation rejection it recorded), never from the
    /// global last operation entry — a call refused at `prepare` records a rejected call
    /// without pushing an operation entry, so `entries.last()` can belong to an older call.
    pub(super) async fn run_delivery_draft(
        &mut self,
        draft: &ToolCallDraft,
    ) -> Result<(ToolStop, bool), LoopError> {
        let entries_before = self.operations.entries.len();
        let rejected_before = self.rejected_calls.len();
        let stop = self.run_tool_call(draft).await?;
        let new_entries = &self.operations.entries[entries_before..];
        let new_rejected = &self.rejected_calls[rejected_before..];
        let committed = matches!(&stop, ToolStop::Continue)
            && new_entries.len() == 1
            && new_entries[0].outcome == Some(Outcome::Succeeded)
            && new_rejected.is_empty();
        Ok((stop, committed))
    }

    /// Runs one call to completion: everything above the barrier, then the side effect, then
    /// its result.
    pub(super) async fn run_tool_call(
        &mut self,
        draft: &ToolCallDraft,
    ) -> Result<ToolStop, LoopError> {
        let cancel = self.control.cancel.clone();
        match self.begin_tool_call(draft).await? {
            CallDispatch::Settled => {
                self.note_refused_step(draft);
                Ok(ToolStop::Continue)
            }
            CallDispatch::Refused(stop) => {
                self.note_refused_step(draft);
                Ok(stop)
            }
            CallDispatch::Started(started) => {
                let mut started = started;
                // Starting: the gate past every decision and past the execute barrier. A stop
                // here closes the operation as never started — the barrier was crossed,
                // nothing ran.
                let starting = self.start_gate(&started).await?;
                if let Some(stop) = starting.stop {
                    return Ok(stop);
                }
                // The question this call carries is put to the person here, once the
                // `Starting` gate has let it through: a hook that refuses the call there must
                // not have shown a card first, and a person who answered must not read that
                // nothing ran.
                let asked = self.ask_person_for_started(&mut started).await?;
                // The hook may have waited on a host, and a question may have waited on a
                // person. Ask the exec-point questions again on the bytes that are about to
                // run: the policy, the approval and the target can all have moved while
                // either wait was in progress, and the `started` row written above is a
                // statement about an operation, not a licence to run it regardless.
                //
                // `starting.entered_chain` was latched before the chain ran, so a hook that
                // paused or unregistered itself while it served the wait still counts as a
                // wait that needs the recheck.
                if (starting.entered_chain || asked)
                    && !self.refresh_exec_point(&mut started).await?
                {
                    return Ok(ToolStop::Continue);
                }
                // BeforeExecute: the last extension point, after every question and every
                // decision above. A stop closes the call as never started, with the same
                // result and rewind settlement a `Starting` stop writes.
                let before_execute = self.before_execute_gate(&started).await?;
                if let Some(stop) = before_execute.stop {
                    return Ok(stop);
                }
                // This point may wait on a host too, so a call that actually entered its chain
                // is asked the exec-point questions once more on the bytes about to run. The
                // answers above are one wait old, and an authorization or a target can move in
                // that wait exactly as it can at `Starting`.
                if before_execute.entered_chain && !self.refresh_exec_point(&mut started).await? {
                    return Ok(ToolStop::Continue);
                }
                // Last look at the stop flag before the side effect. A cancel that landed
                // during the wait is not turned into a run by the hook having answered.
                if self.cancelled() {
                    let summary = unstarted_sibling(&started.descriptor.name, &ToolStop::Cancelled);
                    self.close_unstarted(&started, &summary, ErrorClass::Cancelled)
                        .await?;
                    return Ok(ToolStop::Cancelled);
                }
                // Counted here, not in the finish: this is the number of side effects the
                // turn started, and a call a hook stopped at `Starting` or `BeforeExecute`
                // never became one.
                self.tool_executions += 1;
                if self.runner.config.fish_school_enabled
                    && started.descriptor.effect_class.can_change_workspace()
                {
                    let root = self.runner.policy.workspace_root.as_str();
                    let merge_targets = if started.descriptor.name == "task.merge" {
                        started
                            .tool
                            .rewind_targets(&started.prepared, &started.tool_context)
                            .unwrap_or_default()
                    } else {
                        Vec::new()
                    };
                    self.fish_review.capture_original_baseline(
                        root,
                        &started.prepared,
                        &started.descriptor,
                    );
                    for target in merge_targets {
                        if target.target_kind == TargetKind::File {
                            if let Some(path) = workspace_path_inside(root, &target.normalized) {
                                self.fish_review.capture_original_baseline_for_path_in(
                                    root,
                                    &started.prepared.operation_id,
                                    &path,
                                );
                            }
                        }
                    }
                    started.review_workspace_before =
                        review_workspace_baseline(root, self.fish_review.tracked_paths());
                    started.review_tracking_overflow = self.fish_review.has_tracked_overflow();
                }
                // Asked once, before this call's result is written: a group closes with the
                // set of subscribers it started with, so a registration that lands while the
                // call is running is seen from the next group on.
                let subscriptions = self.result_point_subscriptions();
                let display = Arc::clone(&self.control.display);
                let identity = started.operation_identity.clone();
                let name = started.descriptor.name.clone();
                let execution = with_progress(
                    display,
                    identity,
                    &name,
                    started.tool.execute_auxiliary_anchored(
                        &started.prepared,
                        started.tool_context.clone(),
                        cancel,
                        &started.facts.auxiliary_observed,
                    ),
                )
                .await;
                let receipt = self
                    .finish_tool_call(*started, execution, subscriptions)
                    .await?;
                if let Some(stop) = self.deliver_finish_receipt(receipt).await? {
                    return Ok(stop);
                }
                Ok(ToolStop::Continue)
            }
        }
    }

    /// The groups a reply's calls are dispatched in, as index ranges of `drafts` (P1-9).
    ///
    /// The rule lives in [`parallel::dispatch_groups`]: it is about the config, the registry
    /// and the reply's own order, and nothing about this session.
    pub(super) fn dispatch_groups(&self, drafts: &[ToolCallDraft]) -> Vec<std::ops::Range<usize>> {
        parallel::dispatch_groups(&self.runner.config, &self.runner.tools, drafts)
    }

    /// Runs one group: every call reaches the execute barrier, the side effects run together,
    /// then every result is written in the order the calls were asked for.
    ///
    /// What a batch changes is only how *independent* calls' records interleave. Each call
    /// still writes its own `tool_call`, intent, permission decision, `authorized`/`started`
    /// and `tool_result`, and each call's chain is in order. A group of one is dispatched
    /// exactly like a serial call.
    ///
    /// A failed execution is an outcome and does not travel: `ToolExecution` carries the
    /// failure, so one call failing, timing out or coming back cancelled leaves its siblings
    /// running and recording — only what *depended* on a failure may be aborted, and a
    /// read-only sibling declared that it depends on nothing. A harness error (a store write
    /// that cannot be made) does propagate: at that point no call in the group has a record
    /// that can be trusted.
    pub(super) async fn run_tool_batch(
        &mut self,
        drafts: &[ToolCallDraft],
    ) -> Result<ToolStop, LoopError> {
        let cancel = self.control.cancel.clone();
        // Unboxed: `CallDispatch::Started` carries a `Box` so the enum stays small on the
        // `Result` return of `begin_tool_call`, but a `Vec<Box<_>>` here would only add an
        // allocation per call — the struct is moved once and never behind a pointer.
        let mut started: Vec<StartedCall> = Vec::new();
        for (index, draft) in drafts.iter().enumerate() {
            // **Before** the barrier, not only after it. A stop that landed while the
            // previous call of this group was being prepared would otherwise let this call
            // run its permission evaluation, ask a person, and write an intent — all for a
            // turn that has already stopped. Checking here means the calls after the stop
            // are recorded as never started, which is what they are.
            if self.cancelled() {
                // One policy for both checks: the calls behind this group's barrier are
                // closed as never started (they would otherwise be left for the recovery
                // settlement to read as possibly executed), and the calls from this one on
                // are recorded once each, with the cancelled shape a serial call gets.
                return self.stop_batch(started, &drafts[index..]).await;
            }
            match self.begin_tool_call(draft).await? {
                CallDispatch::Started(call) => started.push(*call),
                CallDispatch::Settled => self.note_refused_step(draft),
                CallDispatch::Refused(stop) => {
                    self.note_refused_step(draft);
                    // The call at `index` is settled by `begin_tool_call`; the ones after it
                    // were asked for in the same reply and never reached, and a reply must
                    // not be recorded as asking for less than it did.
                    self.record_stopped_reply(&drafts[index + 1..], &stop)
                        .await?;
                    self.abandon_started(started, &stop).await?;
                    return Ok(stop);
                }
            }
            if self.cancelled() {
                // The same policy as the check above, and it has to be the same: a call that
                // crossed its barrier must get one paired result either way.
                return self.stop_batch(started, &drafts[index + 1..]).await;
            }
            // The window between this group's two cancel checks: the call above has crossed
            // its barrier and the next one has not been prepared yet. Only another thread can
            // put a stop here; the seam is what lets a test do it deterministically.
            pet_kernel::failpoint::hit(BATCH_BETWEEN_CANCEL_CHECKS);
        }
        // Starting, in call order, before any side effect of this group begins. The point is
        // per call, so the chain of the first call runs before the second call's — the order
        // the model asked for, which is the only order a batch's hooks can honestly claim.
        // `entered_chain` is latched per call before its chain runs, so a hook that pauses
        // itself while it waits still counts as a wait the recheck below has to answer for.
        let mut stopped: Option<(usize, ToolStop)> = None;
        let mut starting_entered_chain: Vec<bool> = Vec::with_capacity(started.len());
        for (index, call) in started.iter().enumerate() {
            let gate = self.start_gate(call).await?;
            starting_entered_chain.push(gate.entered_chain);
            if let Some(stop) = gate.stop {
                stopped = Some((index, stop));
                break;
            }
        }
        if let Some((blocked, stop)) = stopped {
            // The whole group stops: the blocked call is closed by `start_gate`, and the
            // siblings it caught behind the barrier are closed here. None of them ran, and
            // a `started` transition with no result would otherwise be left to the recovery
            // settlement to guess about.
            for (index, call) in started.iter().enumerate() {
                if index != blocked {
                    let summary = unstarted_sibling(&call.descriptor.name, &stop);
                    self.close_unstarted(call, &summary, unstarted_class(&stop))
                        .await?;
                }
            }
            return Ok(stop);
        }
        // The questions this group carries, in call order, once every `Starting` gate has let
        // its call through. Asking here rather than above the barrier is the point: a
        // `Starting` block must not have put a card in front of a person for a call that then
        // never ran, and a person answers one card at a time, in the order the model asked.
        let mut asked = false;
        for call in started.iter_mut() {
            asked |= self.ask_person_for_started(call).await?;
        }
        // The gates may have waited on a host and the questions on a person, so every call
        // that passed one is asked the exec-point questions again before this group's side
        // effects begin. The pass runs after *all* gates on purpose: a change made while the
        // second call's hook waited must still be caught for the first call, which passed its
        // gate earlier.
        if starting_entered_chain.iter().any(|entered| *entered) || asked {
            let mut survivors: Vec<StartedCall> = Vec::with_capacity(started.len());
            for mut call in started {
                if self.refresh_exec_point(&mut call).await? {
                    survivors.push(call);
                }
            }
            started = survivors;
        }
        // BeforeExecute, in call order, once every check above is behind each call. The first
        // refusal ends the group: nothing of it runs, even though every call had already
        // passed its own `Starting` gate — a gate that let a call through is not a promise
        // that its sibling will run. The refused call is closed by the gate itself; the
        // siblings are closed here, so no `started` row is left for the recovery settlement
        // to read as possibly executed.
        let mut refusal: Option<(usize, ToolStop)> = None;
        let mut before_execute_entered_chain: Vec<bool> = Vec::with_capacity(started.len());
        for (index, call) in started.iter().enumerate() {
            let gate = self.before_execute_gate(call).await?;
            before_execute_entered_chain.push(gate.entered_chain);
            if let Some(stop) = gate.stop {
                refusal = Some((index, stop));
                break;
            }
        }
        if let Some((refused, stop)) = refusal {
            for (index, call) in started.iter().enumerate() {
                if index != refused {
                    let summary = unstarted_sibling(&call.descriptor.name, &stop);
                    self.close_unstarted(call, &summary, unstarted_class(&stop))
                        .await?;
                }
            }
            return Ok(stop);
        }
        // This point can wait on a host the way `Starting` can, so the exec-point questions are
        // asked again once every gate has answered. One wait anywhere in the group makes every
        // survivor's earlier answer stale: the calls share this pass, and a policy save, an
        // expiring approval or a moved target is a fact about the bytes all of them are about
        // to run — not only about the call whose hook happened to serve the wait. A group with
        // no chain at all cannot have waited and keeps the one read per call it always made.
        // A refusal culls that call alone — the same single-cull shape the `Starting` pass
        // uses, and not a group stop: only a hook's own block above ends the group.
        if before_execute_entered_chain.iter().any(|entered| *entered) {
            let mut survivors: Vec<StartedCall> = Vec::with_capacity(started.len());
            for mut call in started {
                if self.refresh_exec_point(&mut call).await? {
                    survivors.push(call);
                }
            }
            started = survivors;
        }
        // Last look at the stop flag before the side effects begin. A cancel that landed
        // during a wait is not turned into a run by the hooks having answered.
        if self.cancelled() {
            for call in &started {
                let summary = unstarted_sibling(&call.descriptor.name, &ToolStop::Cancelled);
                self.close_unstarted(call, &summary, ErrorClass::Cancelled)
                    .await?;
            }
            return Ok(ToolStop::Cancelled);
        }
        // Counted once per call about to run, after the gate: a call the point stopped never
        // became a side effect this turn started.
        self.tool_executions += started.len() as u64;
        if self.runner.config.fish_school_enabled
            && started
                .iter()
                .any(|call| call.descriptor.effect_class.can_change_workspace())
        {
            let root = self.runner.policy.workspace_root.clone();
            let tracked =
                review_workspace_baseline(root.as_str(), self.fish_review.tracked_paths());
            let overflow = self.fish_review.has_tracked_overflow();
            for call in started.iter_mut() {
                if call.descriptor.effect_class.can_change_workspace() {
                    let merge_targets = if call.descriptor.name == "task.merge" {
                        call.tool
                            .rewind_targets(&call.prepared, &call.tool_context)
                            .unwrap_or_default()
                    } else {
                        Vec::new()
                    };
                    self.fish_review.capture_original_baseline(
                        root.as_str(),
                        &call.prepared,
                        &call.descriptor,
                    );
                    for target in merge_targets {
                        if target.target_kind == TargetKind::File {
                            if let Some(path) =
                                workspace_path_inside(root.as_str(), &target.normalized)
                            {
                                self.fish_review.capture_original_baseline_for_path_in(
                                    root.as_str(),
                                    &call.prepared.operation_id,
                                    &path,
                                );
                            }
                        }
                    }
                    call.review_workspace_before = tracked.clone();
                    call.review_tracking_overflow = overflow;
                }
            }
        }
        // One answer for the whole group, taken before its first result is written: the
        // point's subscribers are what the group started with, and a registration that lands
        // while a call runs takes effect from the next group.
        let subscriptions = self.result_point_subscriptions();
        match started.len() {
            0 => return Ok(ToolStop::Continue),
            1 => {
                let call = started.pop().expect("one started call");
                let display = Arc::clone(&self.control.display);
                let identity = call.operation_identity.clone();
                let name = call.descriptor.name.clone();
                let execution = with_progress(
                    display,
                    identity,
                    &name,
                    call.tool.execute_auxiliary_anchored(
                        &call.prepared,
                        call.tool_context.clone(),
                        cancel,
                        &call.facts.auxiliary_observed,
                    ),
                )
                .await;
                let receipt = self
                    .finish_tool_call(call, execution, subscriptions)
                    .await?;
                if let Some(stop) = self.deliver_finish_receipt(receipt).await? {
                    return Ok(stop);
                }
                return Ok(ToolStop::Continue);
            }
            _ => {}
        }
        let mut futures: Vec<parallel::Pending<'_, ToolExecution>> =
            Vec::with_capacity(started.len());
        for call in &started {
            futures.push(Box::pin(with_progress(
                Arc::clone(&self.control.display),
                call.operation_identity.clone(),
                &call.descriptor.name,
                call.tool.execute_auxiliary_anchored(
                    &call.prepared,
                    call.tool_context.clone(),
                    cancel.clone(),
                    &call.facts.auxiliary_observed,
                ),
            )));
        }
        // Every future is driven to completion and the answers come back in call order, so
        // each result still belongs to the operation id its own records were written under.
        let executions = parallel::join_all(futures).await;
        // Every result of the group — and its projection and ledger fact — is written before
        // either result point is told about any of them: a store, rewind, plan or projection
        // failure above returns here and the group delivers nothing, and the callbacks below
        // follow the surviving call order rather than the order the executions finished in.
        let mut receipts: Vec<FinishReceipt> = Vec::new();
        for (call, execution) in started.into_iter().zip(executions) {
            // One group answer for every call of the group: the snapshot is small (a session
            // id, a point, a bound) and each receipt carries its own copy to delivery.
            receipts.push(
                self.finish_tool_call(call, execution, subscriptions.clone())
                    .await?,
            );
        }
        for receipt in receipts {
            if let Some(stop) = self.deliver_finish_receipt(receipt).await? {
                return Ok(stop);
            }
        }
        Ok(ToolStop::Continue)
    }

    /// Records the calls of this group that a tool-side stop caught before they were reached.
    ///
    /// A block and a cancel already have their own shapes and their own words; this only
    /// chooses between them, so a reply that asked for five things is never recorded as
    /// asking for two.
    async fn record_stopped_reply(
        &mut self,
        drafts: &[ToolCallDraft],
        stop: &ToolStop,
    ) -> Result<(), LoopError> {
        match stop {
            ToolStop::Blocked {
                point,
                hook_id,
                reason,
            } => {
                self.record_blocked_calls(drafts, *point, hook_id, reason)
                    .await
            }
            ToolStop::Cancelled => self.record_cancelled_calls(drafts).await,
            ToolStop::OutOfTime => self.record_timed_out_calls(drafts).await,
            ToolStop::Continue => Ok(()),
        }
    }

    /// Ends a batch because a stop landed between two of its calls.
    ///
    /// The one policy both checks use: the calls that crossed their barrier are closed as
    /// never started — the harness knows `Tool::execute` was never called, and a bare
    /// `started` row would let the recovery settlement read them as possibly executed — and
    /// the calls the loop never reached are recorded once each as cancelled. `remaining`
    /// starts at the call the loop has not prepared.
    async fn stop_batch(
        &mut self,
        started: Vec<StartedCall>,
        remaining: &[ToolCallDraft],
    ) -> Result<ToolStop, LoopError> {
        // Reply order: the calls that were prepared come before the ones that were not, so
        // their results are written first.
        self.abandon_started(started, &ToolStop::Cancelled).await?;
        self.record_cancelled_calls(remaining).await?;
        Ok(ToolStop::Cancelled)
    }

    /// Closes calls that crossed the barrier but will not run because the group's turn stopped.
    async fn abandon_started(
        &mut self,
        calls: Vec<StartedCall>,
        stop: &ToolStop,
    ) -> Result<(), LoopError> {
        for call in calls {
            let summary = unstarted_sibling(&call.descriptor.name, stop);
            self.close_unstarted(&call, &summary, unstarted_class(stop))
                .await?;
        }
        Ok(())
    }

    /// Puts this call's question to the person, if it has one, and hands the answer back.
    ///
    /// Called **after** `Starting`, never before it: a hook that refuses the call at that gate
    /// must not have put a card in front of a person first. `BeforeExecute` runs later, after
    /// the answer, so a refusal there is the one shape where a person answered a call that
    /// then did not run — the answer is on the record either way, and the result still says
    /// `not_started`. The answer is written into `call.prepared` because that is the value
    /// `Tool::execute` sees.
    ///
    /// Returns whether a question was actually put, which is also whether this call may have
    /// waited on a person: the caller asks the exec-point questions again when it may have.
    ///
    /// Four rules, in the order they matter:
    ///
    /// 1. **The question is durable before anyone is asked.** `question_pending` is written
    ///    first, so a window that reconnects rebuilds the same card from the record — and a
    ///    process that restarts finds no waiter, which is the honest outcome: the question is
    ///    a fact about an attempt that ended, not an open door a late answer can walk through.
    /// 2. **Unattended is answered, not waited.** A turn with no interface gets `unavailable`
    ///    immediately and continues with the default the model declared. Waiting for a person
    ///    who is not there is a turn that never finishes.
    /// 3. **The wait is bounded and cancellable.** A person who steps away, or a turn the user
    ///    stops, both resolve to a named status (`expired` / `cancelled`) rather than a hang.
    /// 4. **The same question is asked once per turn.** The key is what the question *is* — its
    ///    text and its choices — so a model that repeats a call gets the first answer again
    ///    instead of putting a second card in front of the same person.
    ///
    /// Nothing here reads the answer as anything but text: the result the tool renders carries
    /// it verbatim plus [`pet_kernel::question::NOT_A_PERMISSION`], and no grant, approval or
    /// policy change is written.
    async fn ask_person_for_started(&mut self, call: &mut StartedCall) -> Result<bool, LoopError> {
        let Some(question) = call.prepared.question.clone() else {
            return Ok(false);
        };
        let operation_id = call.operation_id.clone();
        let request_id = call.request_id.clone();
        let question_id = format!("question:{}", operation_id.trim_start_matches("operation:"));
        let key = question.identity();
        let operation_identity = self.identity.clone().with_operation(&operation_id);
        if let Some(previous) = self.asked_questions.get(&key).cloned() {
            let answer = QuestionAnswer {
                status: QuestionStatus::Reused,
                ..previous
            };
            let payload = self.question_answered_payload(&question_id, &operation_id, &answer);
            self.emit(Category::QuestionAnswered, &operation_identity, payload)
                .await?;
            call.prepared.question = Some(question.with_answer(answer));
            return Ok(true);
        }

        let asked_at = now_rfc3339_millis();
        let timeout_ms = self.runner.config.question_timeout_ms;
        let expires_at = in_millis(timeout_ms);
        let pending = self.question_pending_payload(
            &question_id,
            &operation_id,
            &request_id,
            &question,
            &asked_at,
            &expires_at,
        );
        self.emit(Category::QuestionPending, &operation_identity, pending)
            .await?;

        let attendable = self.runner.config.interactive && self.runner.config.ui_available;
        let answer = if !attendable {
            QuestionAnswer::unavailable(
                question.revision,
                now_rfc3339_millis(),
                format!(
                    "nobody can be asked in this turn (`interactive: {}`, `uiAvailable: {}`), so \
                     the default you declared stands",
                    self.runner.config.interactive, self.runner.config.ui_available
                ),
            )
        } else {
            let request = QuestionRequest {
                identity: operation_identity.clone(),
                question_id: question_id.clone(),
                request_id: request_id.clone(),
                operation_id: operation_id.clone(),
                question_revision: question.revision,
                expires_at: expires_at.clone(),
                text: question.text.clone(),
                options: question.options.clone(),
                default_answer: question.default_answer.clone(),
            };
            let waiting_since = Instant::now();
            let reply = tokio::select! {
                reply = self.runner.questions.ask(request) => reply,
                _ = self.control.cancel.cancelled() => QuestionReply::cancelled(
                    now_rfc3339_millis(),
                    "the turn was cancelled while this question was pending",
                ),
                _ = tokio::time::sleep(Duration::from_millis(timeout_ms)) => QuestionReply::expired(
                    now_rfc3339_millis(),
                    format!("nobody answered within {timeout_ms} ms, so the default you declared \
                             stands"),
                ),
            };
            self.question_wait_ms += waiting_since.elapsed().as_millis() as u64;
            match reply.status {
                QuestionStatus::Answered => QuestionAnswer::answered(
                    reply.text.unwrap_or_default(),
                    question.revision,
                    reply.answered_at,
                ),
                // `Reused` is this loop's own status and can never come from a broker: a
                // broker that claims it is claiming an answer nobody gave.
                QuestionStatus::Reused => QuestionAnswer::unavailable(
                    question.revision,
                    reply.answered_at,
                    "the question source answered with a status only this turn may produce, so \
                     no answer was taken",
                ),
                other => QuestionAnswer::without_a_person(
                    other,
                    question.revision,
                    reply.answered_at,
                    reply
                        .reason
                        .unwrap_or_else(|| "no answer reached this turn".to_string()),
                ),
            }
        };

        let payload = self.question_answered_payload(&question_id, &operation_id, &answer);
        self.emit(Category::QuestionAnswered, &operation_identity, payload)
            .await?;
        self.asked_questions.insert(key, answer.clone());
        call.prepared.question = Some(question.with_answer(answer));
        Ok(true)
    }

    fn question_pending_payload(
        &self,
        question_id: &str,
        operation_id: &str,
        request_id: &str,
        question: &QuestionAsk,
        asked_at: &str,
        expires_at: &str,
    ) -> Value {
        serde_json::json!({
            "questionId": question_id,
            "questionRevision": question.revision,
            "operationId": operation_id,
            "requestId": request_id,
            "question": question.text,
            "options": question.options,
            "defaultAnswer": question.default_answer,
            "askedAt": asked_at,
            "expiresAt": expires_at,
        })
    }

    fn question_answered_payload(
        &self,
        question_id: &str,
        operation_id: &str,
        answer: &QuestionAnswer,
    ) -> Value {
        let mut payload = serde_json::json!({
            "questionId": question_id,
            "questionRevision": answer.question_revision,
            "operationId": operation_id,
            "status": answer.status.as_str(),
            "answeredAt": answer.answered_at,
            "answeredBy": answer.responded_by,
        });
        if let Some(text) = &answer.text {
            payload["answer"] = Value::String(text.clone());
        }
        if let Some(reason) = &answer.reason {
            payload["reason"] = Value::String(reason.clone());
        }
        payload
    }

    /// Whether this turn's declared verification is the artifacts kind.
    pub(super) fn verification_is_artifacts(&self) -> bool {
        self.request
            .verification
            .as_ref()
            .map(VerifySpec::is_artifacts)
            .unwrap_or(false)
    }

    /// Records the file a successful write left behind, with the digest read back now.
    ///
    /// Only writes count. A read, a listing, a process run or a delete leaves nothing an
    /// artifacts check could stand on, and a tool that did not succeed wrote nothing this
    /// turn may be judged on. The path is the one the tool's own `prepare` observed —
    /// already normalized and inside the workspace — never one taken from the model's
    /// arguments.
    ///
    /// The digest is this process's own read of the file *after* the write completed.
    /// Reusing the tool's reported digest would make the expectation a copy of what the
    /// tool claimed, and the point of an independent checker is that it measures the file
    /// against something the writer did not supply.
    fn record_turn_artifact(
        &mut self,
        descriptor: &ToolDescriptor,
        prepared: &PreparedCall,
        execution: &ToolExecution,
    ) {
        if execution.outcome != Outcome::Succeeded
            || descriptor.read_only
            || descriptor.effect_class != EffectClass::Write
        {
            return;
        }
        let Some(observation) = &prepared.observation else {
            return;
        };
        if observation.target_kind != TargetKind::File {
            return;
        }
        let path = observation.normalized.clone();
        let digest = std::fs::read(&path).ok().map(|bytes| sha256_digest(&bytes));
        let entry = ArtifactEntry::new(path.clone(), digest);
        match self
            .artifacts
            .iter_mut()
            .find(|existing| existing.path == path)
        {
            // Last write wins. The check is about the state the turn left behind, and one
            // path written twice has one final state.
            Some(existing) => *existing = entry,
            None => self.artifacts.push(entry),
        }
    }

    /// Records the files an execution reported changing in the workspace.
    ///
    /// A program has no target path: `exec.run`'s writes cannot be attributed by
    /// `prepare`, so the tool compares the workspace before and after the child and hands
    /// the difference back in its structured details. This method decides whether to
    /// *trust* that block, which is a different question from whether the tool computed it:
    ///
    /// * every path must resolve inside this turn's workspace. A block that names a path
    ///   outside the fence contributes nothing, whatever it claims — a tool's bug must not
    ///   be able to widen what a verification stands on;
    /// * the digest recorded here is this process's own read of the file, not the one the
    ///   block carries, so the expectation never becomes a copy of the tool's claim;
    /// * a path that will not read back is kept with no digest, which the checker reports
    ///   as a failure rather than as a pass.
    ///
    /// The exit code is deliberately not a filter: an experiment that fails can still
    /// leave the report or the figure the check is about, and artifacts mode judges
    /// landing and structure, not success.
    /// Takes the media facts an execution reported, and states what became of them.
    ///
    /// Nothing is decided here about the wire — that happens per request, from the same
    /// facts. What this does is make the turn's own record say which picture was read and
    /// with which two digests, so "the model was shown the file" is a claim someone can
    /// check instead of an assumption.
    fn collect_read_media(
        &mut self,
        operation_id: &str,
        execution: &ToolExecution,
    ) -> Vec<ToolMediaFact> {
        let mut accepted: Vec<ToolMediaFact> = Vec::new();
        let Some(details) = execution.details.as_ref() else {
            return accepted;
        };
        let Some(list) = details
            .get(pet_kernel::ports::TOOL_MEDIA_KEY)
            .and_then(Value::as_array)
        else {
            return accepted;
        };
        for entry in list {
            let Ok(fact) = serde_json::from_value::<ToolMediaFact>(entry.clone()) else {
                self.control.display.diagnostic(
                    &self.identity,
                    "warning",
                    &format!("{operation_id}: a media fact could not be read and is not reported"),
                );
                continue;
            };
            // One operation may report the same media more than once; a duplicate is the
            // same attribution and is kept once. A different operation reading the same file
            // keeps its own entry, because the attribution is part of what the record says.
            if self.read_media.iter().any(|existing| {
                existing.operation_id == operation_id && same_media_identity(&existing.fact, &fact)
            }) {
                continue;
            }
            self.read_media.push(crate::attachments::ReadMediaFact {
                operation_id: operation_id.to_string(),
                fact: fact.clone(),
                round: self.rounds,
            });
            accepted.push(fact);
        }
        accepted
    }

    fn record_execution_artifacts(&mut self, execution: &ToolExecution) {
        let Some(details) = &execution.details else {
            return;
        };
        let Some(changes) = WorkspaceChanges::from_details(details) else {
            return;
        };
        let root = self.runner.policy.workspace_root.clone();
        // Whatever this loop skips is stated durably, not by a counter here: the execution's
        // own scan carries `refused` (files outside the workspace, and anything else it would
        // not read), `source_complete` (the scan reached the end of the tree) and `dropped`
        // (what a bound cut) in the `tool_result` payload (W70).
        for (path, _reported) in changes.touched() {
            let Some(path) = adoptable_path(&root, path) else {
                continue;
            };
            let digest = std::fs::read(&path).ok().map(|bytes| sha256_digest(&bytes));
            // `digest` is this process's own read, taken after the tool's scan: when the two
            // disagree the bytes moved again in between, and what is recorded stays what this
            // process saw — the record's own digests are the ones the artifacts check measures.
            let entry = ArtifactEntry::new(path.clone(), digest);
            match self
                .artifacts
                .iter_mut()
                .find(|existing| existing.path == path)
            {
                // Last change wins, for the same reason a second write does: the check is
                // about the state the turn left behind, and one path has one final state.
                Some(existing) => *existing = entry,
                None => self.artifacts.push(entry),
            }
        }
    }

    fn decision_payload(
        &self,
        request_id: &str,
        outcome: &pet_kernel::PermissionOutcome,
        approval: Option<pet_kernel::ApprovalBlock>,
    ) -> Value {
        serde_json::to_value(PermissionDecisionPayload {
            request_id: request_id.to_string(),
            decision: outcome.decision,
            decision_reason: outcome.decision_reason,
            rule_source: outcome.rule_source,
            permission_revision: outcome.permission_revision,
            hard_guard: outcome.hard_guard.clone(),
            target_binding: outcome.target_binding.clone(),
            approval,
        })
        .expect("payload serializes")
    }

    /// Writes one call's result, its operation projection and its ledger fact.
    ///
    /// The typed payload comes back with the state this commit set, so the result points can
    /// read the record they are told about instead of decoding the event again. A caller that
    /// did not execute a tool — a refusal, a pre-barrier stop, a synthetic sibling — drops the
    /// receipt: those shapes are not executions, and [`HookPoint::Observe`] is only ever told
    /// about one.
    #[allow(clippy::too_many_arguments)]
    async fn close_operation(
        &mut self,
        identity: &Identity,
        operation_id: &str,
        outcome: Outcome,
        pair_state: PairState,
        summary: Option<&str>,
        error_class: Option<ErrorClass>,
        // The tool's own declaration of whether its side effect had begun (`refusals`
        // explains why the fifth state needs it); `None` for a call refused before
        // `Tool::execute` was ever called.
        //
        // `Some` is also the fact the projection below reads: only a call that reached its
        // execute barrier has a `started` row to rewind, and a `not_started` result for one
        // must rewind it in the same transaction as the result.
        side_effect_started: Option<bool>,
        exit_code: Option<i64>,
        // The claim on the tool's output bytes, if it recorded any. It ends with the result
        // record this call commits — that record is what names the digest.
        output: Option<pet_store::BlobPut>,
        unknown: bool,
        execution_quiescent: Option<bool>,
        truncated: Option<bool>,
        media: Option<&[ToolMediaFact]>,
        artifacts: Option<&ToolArtifactSummary>,
    ) -> Result<CommittedResult, LoopError> {
        // Taken before anything can fail: a block left in the field after a failed settlement
        // would be written under a later operation's identity.
        let plan_block = self.last_plan_block.take();
        // The digest on the result states which bytes its `outputRef` names, so it is derived
        // from that reference — after the last step that could replace the blob, which is the
        // plan revision written by `finish_tool_call` before this call. A digest taken when the
        // tool's own upload landed would name bytes no record points at (D4.5-A4: the field was
        // `None` on every result before it existed). The tool's own claim is not a second source
        // for it; that stays with `progress_digest`, a stall heuristic.
        let output_ref = output.as_ref().map(|put| put.reference().clone());
        let output_digest = output_digest_for(output_ref.as_ref());
        let typed_payload = ToolResultPayload {
            operation_id: operation_id.to_string(),
            outcome,
            pair_state,
            tool_name: None,
            target: None,
            output_ref,
            output_digest,
            summary: summary.map(str::to_string),
            exit_code,
            error_class,
            truncated,
            execution_quiescent,
            late_notice: None,
            // The two digests of every picture this result recorded, durable (X-W5a). The
            // bytes are stripped: the blob store holds them and an event is not a second
            // copy of an image.
            media: media.map(|facts| facts.iter().map(ToolMediaFact::durable).collect()),
            // What this execution changed in the workspace, per file (W41 phase 1). Bounded
            // by the fold above, which also counts every entry the bounds left out — the
            // durable record says how much of the difference it is missing.
            artifacts: artifacts.cloned(),
            plan_revision: self.last_plan_revision.take(),
        };
        let mut result_payload = serde_json::to_value(&typed_payload).expect("payload serializes");
        // The digest of the result record this call is about to commit. It is taken
        // from the payload itself, so it is the same value a reader recomputes from
        // the durable row (canonicalization is order-independent and the store keeps
        // the payload verbatim) — and unlike reading it back off the published batch,
        // it cannot be missing when a fact needs it.
        if let Some(details) = &self.last_plan_revision {
            result_payload["planRevision"] = details.clone();
        }
        let result_digest = payload_digest(&result_payload)
            .map_err(|error| LoopError::Internal(error.to_string()))?;
        let revision_payload = result_payload.get("planRevision").cloned();
        let mut entries = vec![(Category::ToolResult, identity.clone(), result_payload)];
        if let Some(revision) = revision_payload {
            entries.push((Category::PlanRevision, identity.clone(), revision));
        }
        if let Some(block) = plan_block {
            entries.push((Category::LiveContextBlock, identity.clone(), block));
        }
        if unknown {
            // The unknown state says who owes the decision (D4.5-A1). Here the
            // process is still alive and just watched the tool stop or fail to stop,
            // so the owner is this process — but only a person may actually close a
            // `manual_required` unknown (`unknown -> reconciled` needs
            // `attestation=user_attested`), which is why nothing writes that here.
            entries.push((
                Category::OperationTransition,
                identity.clone(),
                serde_json::to_value(OperationTransitionPayload {
                    operation_id: operation_id.to_string(),
                    from_state: OperationState::Started,
                    to_state: OperationState::Unknown,
                    intent_digest: None,
                    authorization_digest: None,
                    authorization_ref: None,
                    reconcile: Some(ReconcileBlock {
                        method: ReconcileMethod::ManualRequired,
                        resolved_state: ResolvedState::Unknown,
                        evidence_ref: None,
                        reconcile_owner: Some(ReconcileOwner::CurrentProcess),
                        attestation: None,
                        note: Some(
                            "the outcome of this operation is unknown; a person has to check the external state"
                                .to_string(),
                        ),
                    }),
                })
                .expect("payload serializes"),
            ));
        } else if matches!(outcome, Outcome::NotStarted) {
            // Nothing ran, and the result is the whole story. A call that crossed its
            // barrier has its row rewound to `intent` **by the projection of this same
            // transaction** — a second commit there would be the crash window this shape
            // exists to close. A call refused before its barrier has no `started` row to
            // rewind; its row is already `intent`.
        } else {
            entries.push((
                Category::OperationTransition,
                identity.clone(),
                serde_json::to_value(OperationTransitionPayload {
                    operation_id: operation_id.to_string(),
                    from_state: OperationState::Started,
                    to_state: OperationState::Observed,
                    intent_digest: None,
                    authorization_digest: None,
                    authorization_ref: None,
                    reconcile: None,
                })
                .expect("payload serializes"),
            ));
            entries.push((
                Category::OperationTransition,
                identity.clone(),
                serde_json::to_value(OperationTransitionPayload {
                    operation_id: operation_id.to_string(),
                    from_state: OperationState::Observed,
                    to_state: OperationState::Committed,
                    intent_digest: None,
                    authorization_digest: None,
                    authorization_ref: None,
                    reconcile: None,
                })
                .expect("payload serializes"),
            ));
        }
        // The state this commit leaves on the row, decided in the same match that writes the
        // projection so the receipt and the row cannot disagree. Both `not_started` shapes end
        // at `intent`: one asks the projection to move a `started` row back, the other finds the
        // row already there and states it below.
        let (projection, projected_state) = match (outcome, unknown) {
            (_, true) => (
                Some((operation_id.to_owned(), OperationState::Unknown)),
                OperationState::Unknown,
            ),
            // A `not_started` result for a call that **crossed the execute barrier** must
            // move its row back to `intent` in the same transaction as the result. Written as
            // two commits (result, then `set_operation_state`), a crash between them leaves a
            // durable result beside a `started` row, and recovery reads that row as "may have
            // executed" and appends a second, contradictory `unknown` result. `Some` here
            // means the row exists in `started` — the projection writer only moves rows out of
            // `started`, so a pre-barrier refusal (whose row is still `intent`) must not ask
            // for it.
            (Outcome::NotStarted, false) if side_effect_started.is_some() => (
                Some((operation_id.to_owned(), OperationState::Intent)),
                OperationState::Intent,
            ),
            (Outcome::NotStarted, false) => (None, OperationState::Intent),
            _ => (
                Some((operation_id.to_owned(), OperationState::Committed)),
                OperationState::Committed,
            ),
        };
        self.emit_with_operation_projection(entries, projection)?;
        // The result record is durable, so it keeps the output bytes readable from here on; the
        // claim that bridged the write and this commit is spent.
        if let Some(put) = output {
            put.adopt();
        }
        // The result record is durable now: that is what makes the operation
        // `committed_before_cancel`, and its digest is the only thing a fact may name.
        self.operations.commit(
            operation_id,
            outcome,
            pair_state,
            error_class,
            exit_code,
            side_effect_started,
            Some(result_digest),
            execution_quiescent,
        );
        if outcome == Outcome::NotStarted && side_effect_started.is_none() {
            // No `started` row was ever written for this call (it was refused before its
            // barrier), so there is nothing to rewind inside the result's transaction; the
            // row is already `intent` and this keeps the historical statement of that.
            self.store().set_operation_state(
                identity,
                operation_id,
                OperationState::Intent,
                None,
            )?;
        }
        Ok(CommittedResult {
            payload: typed_payload,
            state: projected_state,
        })
    }

    /// The server's revision of a `plan.update`, together with the plan it was derived from.
    ///
    /// The parsed plan comes back because the live block is built from this parse rather than a
    /// second one: the revision and the text the block states are then one reading of one
    /// snapshot, and a caller cannot accidentally pair a revision with a different plan.
    fn plan_revision_for(
        &self,
        execution: &ToolExecution,
        arguments: &Value,
        identity: &Identity,
    ) -> Result<(PlanRevision, Plan), String> {
        let details = execution
            .details
            .as_ref()
            .ok_or("plan.update result has no details")?;
        let next_snapshot = details
            .get("plan")
            .ok_or("plan.update details have no plan snapshot")?;
        Plan::parse(&next_snapshot.to_string()).map_err(|error| error.to_string())?;
        let history = self
            .store()
            .writer_history_events(&identity.session_id, &identity.branch_id)
            .map_err(|error| error.to_string())?;
        plan_revision_from_history(self.store(), &history, arguments, identity)
    }

    /// The live block this plan update should write, or `None` when the branch already states
    /// the same plan (or has already retired it).
    ///
    /// Three rules, all decided here so the block and the rendered text cannot disagree:
    ///
    /// * the value is [`Plan::live_block_value`] — the server's snapshot digest and the
    ///   server's rendering, never the tool's own prose;
    /// * the same text is not written twice. A model that repeats its plan would otherwise
    ///   bump the block's revision every round, churning the dynamic tail where live blocks
    ///   ride without stating any new fact;
    /// * an empty plan retires the key. A cleared plan left rendering would be a plan the log
    ///   no longer holds, presented to the next round as a standing fact.
    ///
    /// The newest version of the key is read from the whole log rather than the category's
    /// newest record: goal blocks share the category, and the newest record of the category is
    /// often not this key.
    fn plan_live_block(
        &self,
        plan: &Plan,
        revision: &PlanRevision,
        identity: &Identity,
    ) -> Result<Option<Value>, LoopError> {
        plan_live_block_for(self.store(), plan, revision, identity)
    }

    pub(super) fn tool_context(&self, operation_id: &str, policy: &PolicyConfig) -> ToolContext {
        ToolContext {
            identity: self.identity.clone().with_operation(operation_id),
            workspace_root: std::path::PathBuf::from(&policy.workspace_root),
            permission_revision: policy.permission_revision,
            non_interactive: !self.runner.config.interactive,
            // The one place a reach becomes a fact a tool can read. `answers_scope()` is the
            // permission layer's single projection, so the fence the guard applies and the
            // fence the tool applies are the same decision — a tool that compared tier names
            // would be the second spelling table X14 was.
            outside_workspace: policy.reach_outside_workspace(),
        }
    }

    /// Feed one settled tool step to the shape ceilings (`contracts/budget.md` §3–§5).
    ///
    /// `effective_progress` is decided here, and only here, from the one fact this layer
    /// owns: whether the turn has ever produced this exact answer before. That covers the
    /// contract's "new evidence" kind; the other four (an operation committing, a file
    /// digest changing, a test result changing, a verifier passing) are observed by the
    /// code that settles them, and each is fed through this same call site as it lands —
    /// one counter, many witnesses, never a second counter.
    ///
    /// Output-less results normally fingerprint their summary. An unchanged read instead
    /// fingerprints its revision, so the displayed read count cannot keep a loop alive.
    fn note_progress(
        &mut self,
        descriptor: &ToolDescriptor,
        prepared: &PreparedCall,
        execution: &ToolExecution,
        review_workspace_before: &[(String, PathFingerprint)],
        review_tracking_overflow: bool,
    ) {
        let result_digest = execution.progress_digest();
        let effective_progress =
            !self
                .progress
                .has_seen(&descriptor.name, &prepared.arguments_digest, &result_digest);
        let failure = match execution.outcome {
            Outcome::Failed => Some(progress::FailureClass::ToolFailure),
            _ => None,
        };
        let reading = self.progress.record_tool_step(
            &progress::StepOutcome {
                tool_name: &descriptor.name,
                arguments_digest: &prepared.arguments_digest,
                result_digest: &result_digest,
                read_only: descriptor.read_only,
                effective_progress,
                failure,
            },
            execution.outcome == Outcome::Succeeded,
            Some(prepared),
        );
        if reading.stall_steps == 0 {
            self.last_progress_at = Some(pet_kernel::time::now_epoch_millis() as u64);
        }
        for warning in self.progress.take_warnings() {
            self.control.display.diagnostic(
                &self.identity,
                "progress",
                &format!("Progress warning: {}", warning.message),
            );
            self.pending_progress_warnings.push(warning);
        }
        if execution.outcome == Outcome::Succeeded && !self.workspace_deliverable_written {
            let wrote = if descriptor.effect_class == EffectClass::Write {
                // Committed paths from a Write tool must actually resolve inside this
                // workspace: a policy-permitted write outside it is not a deliverable write.
                execution_committed_paths(
                    &self.runner.policy.workspace_root,
                    prepared,
                    descriptor,
                    execution,
                )
                .iter()
                .any(|(_, inside)| *inside)
            } else {
                workspace_change(
                    prepared,
                    descriptor,
                    execution,
                    review_workspace_before,
                    review_tracking_overflow,
                ) == WorkspaceChange::Observed
            };
            if wrote {
                self.workspace_deliverable_written = true;
            }
        }
        let verification_candidate = super::finish::exec_verification_candidate(
            prepared,
            execution,
            &self.runner.policy.workspace_root,
        );
        let is_verification_candidate = super::finish::record_verification_candidate(
            &mut self.verification_candidates,
            verification_candidate,
        );
        if self.runner.config.fish_school_enabled {
            let change = workspace_change(
                prepared,
                descriptor,
                execution,
                review_workspace_before,
                review_tracking_overflow,
            );
            apply_workspace_evidence(&mut self.fish_review, prepared, change);
            let root = self.runner.policy.workspace_root.clone();
            if change != WorkspaceChange::ProvenUnchanged {
                let operation_id = prepared.operation_id.as_str();
                let change_bindings = execution_baseline_bindings(&root, execution);
                let tracked_bindings = tracked_baseline_bindings(&root, review_workspace_before);
                for binding in change_bindings
                    .iter()
                    .chain(tracked_bindings.iter())
                    .cloned()
                {
                    self.fish_review
                        .bind_original_baseline_in(operation_id, binding);
                }
                let workspace = WorkspaceRoot::new(&root);
                let mut reported: Vec<(String, bool)> = Vec::new();
                let mut seen: HashMap<String, usize> = HashMap::new();
                for binding in change_bindings.iter().chain(tracked_bindings.iter()) {
                    let inside = workspace.contains_display(&binding.path);
                    push_identity_path(&mut reported, &mut seen, binding.path.clone(), inside);
                }
                for (path, inside) in
                    execution_committed_paths(&root, prepared, descriptor, execution)
                {
                    push_identity_path(&mut reported, &mut seen, path, inside);
                }
                if !reported.is_empty() {
                    let classified: Vec<(String, bool)> = reported
                        .into_iter()
                        .map(|(path, inside)| {
                            let scan_covered = inside
                                && pet_tools::path_is_covered_by_scan_display(
                                    workspace.display(),
                                    &path,
                                );
                            (path, scan_covered)
                        })
                        .collect();
                    self.fish_review.note_changed_paths_in(
                        operation_id,
                        classified
                            .iter()
                            .map(|(path, scan_covered)| (path.as_str(), *scan_covered)),
                    );
                }
            }
            // Record this execution's scan coverage only after binding its own changes:
            // the coverage is history for later operations, and must not downgrade a
            // Missing proof the same operation's point reads established before it ran.
            if execution.side_effect_started
                && matches!(
                    descriptor.name.as_str(),
                    "exec.run" | "exec.start" | "task.merge"
                )
            {
                self.fish_review
                    .note_execution_side_effect(execution_scan_coverage(execution));
            }
            if let Some(observation) = exec_host_observation(
                prepared,
                execution,
                &self.runner.policy.workspace_root,
                is_verification_candidate,
            ) {
                self.fish_review.note_host_observation(observation);
            }
            if descriptor.name == pet_tools::tasks::SPAWN_TOOL {
                self.fish_spawn_seen = true;
            } else if !descriptor.read_only
                && !self.fish_spawn_seen
                && !self.fish_reminder_pending
                && !self.fish_reminder_sent
            {
                self.fish_reminder_pending = true;
                self.fish_reminder_sent = true;
                self.control.display.diagnostic(
                    &self.identity,
                    "progress",
                    "Fish school: one delegation reminder will be written before the next request",
                );
            }
        }
    }

    /// Feed a call that was refused before execution into the same shape ledger.
    ///
    /// A refusal writes a result but never reaches `finish_tool_call`, so without this the
    /// model could repeat the same denied call forever without any stall counter moving
    /// (plan-mode writes, withheld tools, invalid arguments). A refusal adds no evidence,
    /// so it counts as a stalled step; the tool name and arguments digest keep the entry
    /// visible to the repeat/stall guard.
    fn note_refused_step(&mut self, draft: &ToolCallDraft) {
        let arguments_digest = payload_digest(&draft.arguments).unwrap_or_default();
        let read_only = self
            .runner
            .tools
            .get(&draft.tool_name)
            .map(|tool| tool.descriptor().read_only)
            .unwrap_or(false);
        let reading = self.progress.record_tool_step(
            &progress::StepOutcome {
                tool_name: &draft.tool_name,
                arguments_digest: &arguments_digest,
                result_digest: "refused_before_execution",
                read_only,
                effective_progress: false,
                failure: None,
            },
            false,
            None,
        );
        if reading.stall_steps > 0 {
            for warning in self.progress.take_warnings() {
                self.control.display.diagnostic(
                    &self.identity,
                    "progress",
                    &format!("Progress warning: {}", warning.message),
                );
                self.pending_progress_warnings.push(warning);
            }
        }
    }

    /// Whether every operation this turn dispatched ended as a committed success, and no
    /// call was refused before an operation existed.
    ///
    /// Read out of the turn's own records — the operation ledger that every `tool_result`
    /// commits into, and the refusals that never became operations — never out of the
    /// answer, the summary text or a reason-code string. Both halves are durable facts
    /// before this is asked: `close_operation` writes the `tool_result` and then commits the
    /// ledger entry, and `record_rejected_call` writes an `unpaired_synthetic`
    /// `tool_result` with `outcome: not_started` and keeps the call in `rejected_calls`.
    ///
    /// This is the **strict** fact: nothing was refused and everything succeeded. The one
    /// caller is the branch that writes an answer *about* the operations themselves
    /// ("ran N tool operations; the model stopped without a summary"), where a refusal of
    /// any kind would make that sentence a claim the turn cannot support. The fifth state
    /// asks a different question — see
    /// [`TurnSession::operations_settled_for_delivery`] — because a malformed call that
    /// never ran is not an execution error once the model has been told and has answered.
    ///
    /// An unclosed operation never reaches here as "clean" either: `outcome` is `None`, the
    /// catch-all arm below answers `false`, and `side_effect_unknown` has already refused
    /// the fifth state upstream.
    pub(super) fn operations_ended_clean(&self) -> bool {
        self.rejected_calls.is_empty()
            && self.operations.entries.iter().all(|entry| {
                matches!(
                    (entry.outcome, entry.pair_state),
                    (Some(Outcome::Succeeded), Some(PairState::Paired))
                )
            })
    }

    /// Whether the turn's dispatch record may stand inside `delivered_unverified`.
    ///
    /// The fifth state reports "the answer was delivered and nothing judged it", so the
    /// question is not whether anything was refused — a malformed call the harness refused
    /// before it ran is answered by the very next request, and the model's correction is
    /// what produced the answer — but whether the turn has an execution error its answer
    /// would have to report. [`super::refusals`] owns that line: a committed success, or a
    /// refusal for invalid arguments, settles an operation; a person's refusal, a cancel, a
    /// failed execution and an unknown outcome all keep the turn out of this state.
    ///
    /// Kept apart from [`TurnSession::operations_ended_clean`], which stays the stricter
    /// fact ("nothing was refused and every operation succeeded") for the one branch that
    /// writes an answer *about* the operations themselves.
    pub(super) fn operations_settled_for_delivery(&self) -> bool {
        self.rejected_calls
            .iter()
            .all(|call| super::refusals::call_refused(call.error_class))
            && self.operations.settled_for_delivery()
    }

    /// What keeps the dispatch record out of `delivered_unverified`, in the record's words.
    ///
    /// The prose half of [`TurnSession::operations_settled_for_delivery`]: a call refused
    /// before it ran names its class, and an operation names its own outcome and class. The
    /// terminal that refuses the fifth state quotes this, so it cannot name a reason the gate
    /// never read.
    pub(super) fn unsettled_operations_for_delivery(&self) -> Option<String> {
        if let Some(call) = self
            .rejected_calls
            .iter()
            .find(|call| !super::refusals::call_refused(call.error_class))
        {
            return Some(format!(
                "the call to {} was refused before it ran ({})",
                call.tool_name,
                super::refusals::class_name(call.error_class)
            ));
        }
        self.operations.unsettled_for_delivery()
    }

    /// The tools whose own timeout left their result out of the answer.
    ///
    /// Read for the terminal's words: `web.search` hitting its deadline is why an answer can
    /// be complete and still missing one input, and the record has to say so instead of
    /// leaving the reader to guess which call never came back.
    pub(super) fn timed_out_tools_for_delivery(&self) -> Vec<String> {
        self.operations.timed_out_for_delivery()
    }
}

#[cfg(test)]
mod progress_tests {
    use super::*;
    use std::sync::Mutex;

    /// Records what the tool path said on the diagnostic lane, in order.
    #[derive(Default)]
    struct Beats(Mutex<Vec<(String, String)>>);

    impl crate::DisplaySink for Beats {
        fn display(&self, _update: crate::DisplayUpdate<'_>) {}
        fn diagnostic(&self, _identity: &Identity, kind: &str, note: &str) {
            self.0
                .lock()
                .expect("beats")
                .push((kind.to_string(), note.to_string()));
        }
        fn durable(&self, _event: &EventEnvelope) {}
    }

    fn identity() -> Identity {
        Identity::new("profile", "instance", 1, "backend", "session", "branch")
    }

    #[tokio::test(start_paused = true)]
    async fn a_ten_minute_tool_reports_progress_while_it_runs() {
        // The product ends a turn after 300 s without an event, and `exec.run` accepts a
        // ten-minute deadline: without these beats a legitimate long command is killed as a
        // hung turn (2026-12-11).
        let sink = Arc::new(Beats::default());
        let execution = with_progress(sink.clone(), identity(), "exec.run", async {
            tokio::time::sleep(Duration::from_secs(600)).await;
            ToolExecution::succeeded("done", b"{}".to_vec())
        })
        .await;
        assert_eq!(execution.summary, "done");
        let beats = sink.0.lock().expect("beats");
        // One beat per 30 s; the beat that would land exactly at t=600 races the tool
        // finishing, so 19 or 20 is the honest count. Either way the longest silence is a
        // beat plus a scheduling hiccup, not the ten minutes the tool is allowed to take.
        assert!(
            (19..=20).contains(&beats.len()),
            "600 s at 30 s per beat: {beats:?}"
        );
        assert!(beats.iter().all(|(kind, _)| kind == "progress"));
        assert!(beats[0].1.contains("exec.run"), "{:?}", beats[0]);
        assert!(
            beats[0].1.contains("has not stalled"),
            "the note says the turn is alive, not that it is idle: {:?}",
            beats[0]
        );
    }

    #[tokio::test(start_paused = true)]
    async fn a_short_tool_says_nothing() {
        // A tool that answers inside one interval has no beat to give: the `tool_call` event
        // already told the product the turn is alive.
        let sink = Arc::new(Beats::default());
        let execution = with_progress(sink.clone(), identity(), "fs.read", async {
            tokio::time::sleep(Duration::from_secs(29)).await;
            ToolExecution::succeeded("read", b"{}".to_vec())
        })
        .await;
        assert_eq!(execution.summary, "read");
        assert!(sink.0.lock().expect("beats").is_empty());
    }
}

#[cfg(test)]
mod output_digest_tests {
    use super::*;
    use pet_kernel::canonical::sha256_digest;
    use pet_kernel::time::now_epoch_millis;
    use pet_store::{Store, StoreOptions};
    use pet_tools::{Plan, PlanRevision};
    use serde_json::{json, Value};

    fn temp_store(label: &str) -> Store {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-{label}-{}-{}",
            std::process::id(),
            now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        Store::open(StoreOptions::new(&root, "profile:test", "instance:test", 1))
            .expect("store opens")
    }

    #[test]
    fn a_plan_rewrite_moves_the_recorded_digest_to_the_blob_it_stores() {
        // The bug this pins: the `tool_result` digest was derived from the tool's upload,
        // before `finish_tool_call` replaced that blob with the revision-carrying one — so
        // the record named bytes no record pointed at.
        let store = temp_store("plan-output-digest");
        let mut snapshot: Value =
            json!({"items": [{"id": "step-1", "text": "write the fix", "status": "pending"}]});
        let original = store
            .put_blob(&serde_json::to_vec_pretty(&snapshot).expect("snapshot serializes"))
            .expect("tool blob lands");
        let revision =
            PlanRevision::between("plan:session/branch", &Plan::default(), &Plan::default());
        let (bytes, _) = rewrite_plan_update_snapshot(&mut snapshot, &revision).expect("rewrite");
        let rewritten = store.put_blob(&bytes).expect("revision blob lands");

        // The rewritten bytes are still a snapshot a reader can parse, now carrying the
        // revision the record states.
        let parsed = Plan::parse(std::str::from_utf8(&bytes).expect("snapshot is UTF-8"))
            .expect("the rewritten snapshot parses");
        assert_eq!(parsed.revision(), revision.revision);

        assert_ne!(
            original.digest, rewritten.digest,
            "the revision changes the bytes"
        );
        let recorded = output_digest_for(Some(&rewritten)).expect("bytes means a digest");
        assert_eq!(recorded, rewritten.digest);
        assert_eq!(
            recorded,
            sha256_digest(&store.get_blob(&recorded).expect("blob reads"))
        );
        // The digest from before the rewrite names bytes the record no longer points at.
        assert_ne!(output_digest_for(Some(&original)), Some(recorded));
        // No output at all means neither a reference nor a digest.
        let no_output: Option<pet_kernel::BlobRef> = None;
        assert_eq!(output_digest_for(no_output.as_ref()), None);
    }
}

#[cfg(test)]
mod rejected_target_tests {
    use super::*;

    #[test]
    fn absolute_and_sensitive_paths_are_never_recorded() {
        for path in [
            r"C:\Users\x\.ssh\id_rsa",
            "/home/x/.ssh/id_rsa",
            r"\\server\share\a.txt",
            r"\rooted.txt",
            r"..\secret.txt",
            "src/../secret.txt",
            "~/secret.txt",
            "C:relative.txt",
        ] {
            let target = rejected_call_target("fs.read", &json!({"path": path}));
            assert!(
                target.is_none(),
                "{path} must not become a target: {target:?}"
            );
        }
    }

    #[test]
    fn simple_relative_paths_are_kept_and_control_chars_cleaned() {
        let target = rejected_call_target("fs.write", &json!({"path": "src/a.txt"}))
            .expect("relative path target");
        assert_eq!(target.target_kind, TargetKind::File);
        assert_eq!(target.normalized_target.as_deref(), Some("src/a.txt"));
        assert_eq!(target.version_state, None);
        assert_eq!(target.target_version, None);

        let directory = rejected_call_target("fs.list", &json!({"path": "src"}))
            .expect("relative directory target");
        assert_eq!(directory.target_kind, TargetKind::Directory);
        assert_eq!(directory.normalized_target.as_deref(), Some("src"));

        let cleaned = rejected_call_target("fs.read", &json!({"path": "src/\u{0007}a.txt"}))
            .expect("control char cleaned target");
        assert_eq!(cleaned.normalized_target.as_deref(), Some("src/ a.txt"));

        let boundary = format!("src/{}", "a".repeat(252));
        assert_eq!(boundary.chars().count(), 256);
        assert!(rejected_call_target("fs.read", &json!({"path": boundary})).is_some());
        let too_long = format!("src/{}", "a".repeat(253));
        assert!(rejected_call_target("fs.read", &json!({"path": too_long})).is_none());
    }

    #[test]
    fn only_bare_program_names_are_recorded_for_exec_calls() {
        for program in ["node", "python", "cmd", "python.exe"] {
            let target = rejected_call_target("exec.run", &json!({"program": program}))
                .unwrap_or_else(|| panic!("{program} should be kept"));
            assert_eq!(target.target_kind, TargetKind::Process);
            assert_eq!(target.normalized_target.as_deref(), Some(program));
        }
        for program in [
            r"C:\Windows\System32\cmd.exe",
            "/usr/bin/node",
            "bin/node",
            r"..\node.exe",
            "C:node",
        ] {
            assert!(
                rejected_call_target("exec.run", &json!({"program": program})).is_none(),
                "{program} must not become a target"
            );
        }
        let too_long = "n".repeat(65);
        assert!(rejected_call_target("exec.start", &json!({"program": too_long})).is_none());
    }

    #[test]
    fn sensitive_tool_classes_never_project_targets() {
        for tool in [
            "schedule.create",
            "schedule.update",
            "memory.save",
            "secret.read",
            "config.write",
        ] {
            assert!(
                rejected_call_target(tool, &json!({"path": "src/a.txt"})).is_none(),
                "{tool} must never project a target"
            );
        }
    }

    #[test]
    fn overlong_tool_names_are_truncated_char_safe() {
        let ascii = rejected_tool_name(&"x".repeat(200));
        assert_eq!(ascii.chars().count(), 128);
        assert!(ascii.chars().all(|character| character == 'x'));
        let unicode = rejected_tool_name(&"界".repeat(130));
        assert_eq!(unicode.chars().count(), 128);
        assert!(unicode.chars().all(|character| character == '界'));
        assert_eq!(rejected_tool_name("fs.write"), "fs.write");
    }
}
