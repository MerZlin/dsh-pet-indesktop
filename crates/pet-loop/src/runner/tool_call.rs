use super::{TurnRunner, TurnSession};
use crate::brokers::{
    in_millis, ApprovalDecision, ApprovalReply, ApprovalRequest, QuestionReply, QuestionRequest,
};
use crate::{canonical_facts, succeeded_fact, suffix, LoopConfig, LoopError};
use crate::{parallel, progress};
use pet_kernel::artifacts::{ArtifactEntry, WorkspaceChanges};
use pet_kernel::canonical::{payload_digest, sha256_digest};
use pet_kernel::event::{
    ApprovalResponseKind, Category, Decision, EffectClass, ErrorClass, EventEnvelope,
    OperationState, OperationTransitionPayload, Outcome, PairState, PermissionDecisionPayload,
    ReconcileBlock, ReconcileMethod, ReconcileOwner, ResolvedState, RespondedBy, TargetKind,
    ToolArtifactDropped, ToolArtifactEntry, ToolArtifactRefusal, ToolArtifactSummary,
    ToolCallPayload, ToolResultPayload, VersionState, TOOL_ARTIFACTS_ENTRY_COST,
    TOOL_ARTIFACTS_MAX_BYTES, TOOL_ARTIFACTS_MAX_ENTRIES, TOOL_ARTIFACTS_MAX_PATH_CHARS,
    TOOL_ARTIFACTS_VERSION,
};
use pet_kernel::ports::{
    ApprovalRequirement, MismatchClass, PermissionMode, PermissionRequest, PreparedCall,
    ToolCallDraft, ToolContext, ToolDescriptor, ToolExecution, ToolMediaFact, VerifySpec,
};
use pet_kernel::question::{QuestionAnswer, QuestionAsk, QuestionStatus};
use pet_kernel::time::{now_epoch_millis, now_rfc3339_millis};
use pet_kernel::Identity;
use pet_permission::{
    ApprovalRecord, EvaluationInputs, PolicyConfig, RecheckContext, RecheckVerdict,
};
use pet_store::NewEvent;
use serde_json::{json, Value};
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
/// a tool (`exec.run` accepts a ten-minute deadline, `EXEC_TIMEOUT_MAX_MS`) and the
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

/// The resolved path of `path` when it lands inside `root`, and `None` when it does not.
///
/// The tool that produced the path already resolved it, but this is the decision about
/// what a verification may stand on, so it is made here too: a lexical comparison would
/// accept a junction that points elsewhere, and the candidate is therefore resolved
/// (which follows links and junctions) before the two are compared. Windows paths are
/// compared case-insensitively because the file system is.
fn adoptable_path(root: &str, path: &str) -> Option<String> {
    let candidate = std::path::Path::new(path);
    if !candidate.is_absolute() {
        return None;
    }
    let resolved = pet_kernel::paths::display_path(candidate);
    let root_key = containment_key(root);
    let candidate_key = containment_key(&resolved);
    let inside = candidate_key == root_key
        || candidate_key
            .strip_prefix(root_key.trim_end_matches('/'))
            .map(|rest| rest.starts_with('/'))
            .unwrap_or(false);
    inside.then_some(resolved)
}

fn containment_key(path: &str) -> String {
    let text = pet_kernel::paths::display_path(std::path::Path::new(path))
        .trim_end_matches('/')
        .to_string();
    if cfg!(windows) {
        text.to_lowercase()
    } else {
        text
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
    ) {
        self.dispatched += 1;
        self.entries.push(OperationLedgerEntry {
            operation_id: operation_id.to_string(),
            tool_name: tool_name.to_string(),
            effect_class,
            started: false,
            outcome: None,
            pair_state: None,
            error_class: None,
            exit_code: None,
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
    /// error the answer would have to report. [`super::refusals`] owns the distinction.
    pub(crate) fn settled_for_delivery(&self) -> bool {
        self.entries
            .iter()
            .all(|entry| super::refusals::operation_settled(&entry.delivery_facts()))
    }

    /// The first operation that keeps the turn out of the neutral state, and why.
    ///
    /// The same reading as [`OperationLedger::settled_for_delivery`], in words: a terminal
    /// that refuses the fifth state has to name the fact that refused it, and computing that
    /// fact twice is how a record ends up naming a reason its own gate never looked at.
    pub(crate) fn unsettled_for_delivery(&self) -> Option<String> {
        self.entries
            .iter()
            .find_map(|entry| super::refusals::operation_refusal(&entry.delivery_facts()))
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
/// Holds the identity the model itself proposed — its name and the exact argument bytes —
/// so the refusal can be replayed as a conversation turn instead of a dangling record.
#[derive(Clone, Debug)]
pub(super) struct RejectedCall {
    pub(super) operation_id: String,
    pub(super) tool_name: String,
    /// The arguments as JSON text, exactly what the model sent.
    pub(super) arguments: String,
    /// What the model is told came back: the refusal, in its own words.
    pub(super) answer: String,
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
    prepared: PreparedCall,
    tool_context: ToolContext,
    operation_id: String,
    operation_identity: Identity,
    rewind: Option<Arc<dyn pet_kernel::ports::RewindPort>>,
    rewind_prepared: Option<Value>,
}

/// What one step of a call came to, as far as dispatching it is concerned.
enum CallDispatch {
    /// Finished above the barrier: refused, unknown, unparsable, not offered, revoked or
    /// cancelled. The model's answer and the durable record are already written.
    Settled,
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

impl TurnRunner {
    /// Records a result that arrived after its turn was sealed. It can only enter
    /// the audit trail: no turn advance, no second paired result.
    pub fn record_late_result(
        &self,
        identity: &Identity,
        operation_id: &str,
        outcome: Outcome,
        summary: &str,
    ) -> Result<EventEnvelope, LoopError> {
        let turn_id = identity
            .turn_id
            .clone()
            .ok_or_else(|| LoopError::Internal("late results need a turnId".to_string()))?;
        let turn = self.store.turn(&turn_id)?;
        match turn.and_then(|row| row.terminal_state) {
            Some(_) => {}
            None => {
                return Err(LoopError::Internal(format!(
                    "turn {turn_id} is not terminal; a late result has nowhere to be audited"
                )));
            }
        }
        let payload = serde_json::to_value(ToolResultPayload {
            operation_id: operation_id.to_string(),
            outcome,
            pair_state: PairState::AuditOnly,
            output_ref: None,
            output_digest: None,
            summary: Some(summary.to_string()),
            media: None,
            // Nothing executed in *this* process, so no scan of the tree survives to fold:
            // absent is the honest state, and "nothing changed" would be a claim about a
            // tree nobody looked at.
            artifacts: None,
            exit_code: None,
            error_class: None,
            truncated: None,
            execution_quiescent: None,
            late_notice: Some(true),
        })
        .expect("payload serializes");
        let event_id = format!("event:late-{}-{}", suffix(operation_id), now_epoch_millis());
        let written = self.store.append_events(vec![NewEvent::new(
            event_id,
            Category::ToolResult,
            identity,
            payload,
        )])?;
        let sequence = written[0].sequence;
        let published =
            self.store
                .publish_through(&identity.session_id, &identity.branch_id, sequence)?;
        Ok(published
            .into_iter()
            .next()
            .unwrap_or_else(|| written[0].clone()))
    }
}

impl LoopConfig {
    fn approval_timeout_ms(&self) -> u64 {
        self.approval_timeout_ms
    }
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

    /// Records a call refused before an operation exists: the durable fact and the wire fact.
    ///
    /// The durable half is unchanged from before H0-A07 (`unpaired_synthetic`, no
    /// `tool_call`, no intent, no effect class). The new half is the model-facing answer
    /// this turn keeps, so [`TurnSession::request_messages`] can put it on the next request.
    async fn record_rejected_call(
        &mut self,
        operation_id: &str,
        tool_name: &str,
        arguments: &Value,
        error_class: ErrorClass,
        summary: String,
        answer: String,
    ) -> Result<(), LoopError> {
        let payload = serde_json::to_value(ToolResultPayload {
            operation_id: operation_id.to_string(),
            outcome: Outcome::NotStarted,
            pair_state: PairState::UnpairedSynthetic,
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
        })
        .expect("payload serializes");
        let identity = self.identity.clone().with_operation(operation_id);
        self.emit(Category::ToolResult, &identity, payload).await?;
        self.rejected_calls.push(RejectedCall {
            operation_id: operation_id.to_string(),
            tool_name: tool_name.to_string(),
            arguments: if tool_name == "schedule.create" {
                "{}".to_string()
            } else {
                serde_json::to_string(arguments).unwrap_or_else(|_| "{}".to_string())
            },
            answer,
            error_class,
        });
        Ok(())
    }

    /// Records the calls of one round that the turn never reached because it was stopped.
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
            self.operation_seq += 1;
            let operation_id = format!("operation:{}-{}", self.turn_suffix, self.operation_seq);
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
                format!(
                    "[the harness did not run this call] the turn was cancelled before this \
                     call started, so nothing ran and no side effect happened. {} was asked for \
                     in the same reply as a call that was already running, and the stop arrived \
                     between the two.",
                    draft.tool_name
                ),
            )
            .await?;
        }
        Ok(())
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
    /// been recorded. There is no execution to run and no result to write.
    async fn begin_tool_call(&mut self, draft: &ToolCallDraft) -> Result<CallDispatch, LoopError> {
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
                summary.clone(),
                format!(
                    "[the harness did not run this call] unknown tool {:?}: no tool with that \
                     name is registered for this turn, so nothing ran and no side effect \
                     happened. The tools the harness offers are listed in the capability \
                     snapshot of the system message, and the tool definitions attached to \
                     this request are the complete set.",
                    draft.tool_name
                ),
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
                "Do not submit another schedule change while an earlier effect is unknown.".into(),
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
                summary.clone(),
                format!(
                    "[the harness did not run this call] {}. This turn was told its tools when \
                     it started and nothing was added to them afterwards, so the call was \
                     refused without starting anything. Ask again in the next turn, where the \
                     current configuration decides what is offered.",
                    summary
                ),
            )
            .await?;
            return Ok(CallDispatch::Settled);
        }
        // The reach the tools will use is projected from the **clamped** policy above, not
        // from the frozen one this turn started with: a revocation that landed since must
        // close the fence for this call, the same way it takes a tool away from it.
        let mut tool_context = self.tool_context(&operation_id, &current_policy);
        let prepared = match tool.prepare(&draft.arguments, &tool_context) {
            Ok(prepared) => prepared,
            Err(error) => {
                self.record_rejected_call(
                    &operation_id,
                    &draft.tool_name,
                    &draft.arguments,
                    error.class,
                    error.message.clone(),
                    format!(
                        "[the harness did not run this call] the arguments were rejected before \
                         anything started: {}. Nothing ran and no side effect happened; call \
                         again with arguments that match this tool's schema (the error names \
                         the field).",
                        error.message
                    ),
                )
                .await?;
                return Ok(CallDispatch::Settled);
            }
        };
        let operation_identity = self.identity.clone().with_operation(&operation_id);

        // tool_call + intent in one transaction: the intent exists before any
        // authorization is asked for, and both become visible together.
        let call_payload = serde_json::to_value(ToolCallPayload {
            operation_id: operation_id.clone(),
            tool_name: descriptor.name.clone(),
            tool_implementation_version: descriptor.implementation_version.clone(),
            arguments_digest: prepared.arguments_digest.clone(),
            arguments_ref: Some(
                self.store()
                    .put_blob(draft.arguments.to_string().as_bytes())?,
            ),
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
        // The operation is dispatched: it is on the record from here on, so a cancel
        // that lands later resolves it instead of forgetting it.
        self.operations
            .dispatch(&operation_id, &descriptor.name, descriptor.effect_class);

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
        let evaluated = pet_permission::evaluate(&EvaluationInputs {
            request: &permission_request,
            config: &current_policy,
            grants: &standing_grants,
            approval: None,
            session_revocation_epoch: 0,
        });
        // `config_allow` also records tier and endpoint answers to a hard-guard ask.
        // Only a layer-B policy allow with no independent waiver depends on this list.
        let relies_on_tool_allow = evaluated.decision == Decision::Allow
            && evaluated.rule_source == pet_kernel::event::RuleSource::PolicyConfig
            && evaluated.hard_guard.verdict == Decision::Allow
            && permission_request.mode != PermissionMode::Yolo;
        let mut approval_record: Option<ApprovalRecord> = None;
        let mut decision = evaluated.decision;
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
                    let re_evaluated = pet_permission::evaluate(&EvaluationInputs {
                        request: &permission_request,
                        config: &current_policy,
                        grants: &standing_grants,
                        approval: Some(&record),
                        session_revocation_epoch: 0,
                    });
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
                    decision = Decision::Deny;
                    let mut block = ApprovalRecord {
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
                    block.allow = false;
                    // A human (or the clock that stands in for one) refused this call.
                    // That answer is for this turn: a verification follow-up would ask
                    // the model to keep working, and could only get around the refusal.
                    self.follow_up_blocked = Some(format!(
                        "a human answered {:?} to the request to run {}",
                        kind, descriptor.name
                    ));
                    // F4's other half, "取消授权立即使未启动操作失效": an explicit "no" from
                    // a person to this tool withdraws the standing answers this session had
                    // given to it, so the next call to it asks instead of riding the older
                    // approval. Only this tool's grants go — refusing to run one program is
                    // not a statement about writing a file — and only a *person's* refusal
                    // counts: an expired card, a cancelled turn and a quota refusal are all
                    // "nobody said no", and none of them takes an authorization away.
                    if kind == ApprovalResponseKind::Denied
                        && reply.responded_by == RespondedBy::User
                    {
                        self.runner.revoke_session_grants_for(&descriptor.name);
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
            let summary = if evaluated
                .hard_guard
                .rule_ids
                .iter()
                .any(|rule| rule == "HG-PLAN-READONLY")
            {
                "plan mode refused this call: nothing is written and no process is started \
                 until the plan is approved (HG-PLAN-READONLY); no side effect was started"
                    .to_string()
            } else {
                format!(
                    "{:?} by policy ({:?}); no side effect was started",
                    evaluated.decision, evaluated.decision_reason
                )
            };
            self.close_operation(
                &operation_identity,
                &operation_id,
                Outcome::NotStarted,
                PairState::Paired,
                Some(&summary),
                Some(ErrorClass::PermissionDenied),
                None,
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

        let rewind = self.runner.rewind.clone();
        let prepared = if rewind.is_some() {
            self.ask_person(prepared, &operation_id, &request_id)
                .await?
        } else {
            prepared
        };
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
                    self.close_operation(
                        &operation_identity,
                        &operation_id,
                        Outcome::NotStarted,
                        PairState::Paired,
                        Some(&summary),
                        Some(ErrorClass::ExternalError),
                        None,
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
            self.close_operation(
                &operation_identity,
                &operation_id,
                Outcome::NotStarted,
                PairState::Paired,
                Some("cancelled before execute barrier"),
                Some(ErrorClass::Cancelled),
                None,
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
        // revoked after the decision was taken. This is the second of the two reads plan D1
        // asks for: the dispatch read the generation before deciding, and the side effect
        // reads it again before starting, so nothing starts under a policy nobody read and
        // an approval granted a moment ago cannot cover a revocation that landed since.
        let mut at_barrier = self.runner.policy_for_session(&self.identity.session_id);
        self.snapshot.limit_rule_relaxations(&mut at_barrier);
        // The second read asks the *reach* question too, and the answer can only narrow: a
        // save that took `host-auto` away while this call waited for its approval must not
        // leave the tool layer's fences open for it. `&&` is not an extra rule — both reads
        // come from `reach_outside_workspace()`, so "the stricter of the two" is one line.
        if tool_context.outside_workspace && !at_barrier.reach_outside_workspace() {
            tool_context.outside_workspace = false;
        }
        let new_ask = at_barrier.permission_ask_tools.contains(&descriptor.name)
            && !current_policy
                .permission_ask_tools
                .contains(&descriptor.name);
        let revoked = crate::snapshot::withhold_tool(&at_barrier, &descriptor)
            .or_else(|| new_ask.then(|| "the current rule requires fresh approval".to_string()))
            .or_else(|| {
                (relies_on_tool_allow && !at_barrier.allowed_tools.contains(&descriptor.name)).then(
                    || "the tool allow that authorized this call is no longer in force".into(),
                )
            });
        if let Some(reason) = revoked {
            let summary = format!(
                "{} was revoked before its side effect started: {} took effect in policy \
                 generation {}",
                descriptor.name, reason, at_barrier.permission_revision
            );
            self.close_operation(
                &operation_identity,
                &operation_id,
                Outcome::NotStarted,
                PairState::Paired,
                Some(&summary),
                Some(ErrorClass::PermissionDenied),
                None,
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
            self.audit_policy_read(&operation_id, at_barrier.permission_revision);
            return Ok(CallDispatch::Settled);
        }
        let recheck = tool
            .recheck(&prepared, &tool_context)
            .map_err(|error| LoopError::Internal(format!("recheck failed: {}", error.message)))?;
        if let Some(approval) = &approval_record {
            match pet_permission::verify_execution(
                approval,
                &prepared,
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
                RecheckVerdict::Proceed => {}
                RecheckVerdict::Deny { detail, .. } => {
                    let summary = format!("exec-point recheck denied: {detail}");
                    // The approval this call carried no longer describes the target it
                    // would write: the human's answer is spent, so a follow-up is not
                    // available for the rest of this turn.
                    self.follow_up_blocked = Some(format!(
                        "the approved call to run {} no longer matched its target",
                        descriptor.name
                    ));
                    self.close_operation(
                        &operation_identity,
                        &operation_id,
                        Outcome::NotStarted,
                        PairState::Paired,
                        Some(&summary),
                        Some(ErrorClass::PermissionDenied),
                        None,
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
        } else if !recheck.matched {
            let class = recheck
                .mismatch_class
                .unwrap_or(MismatchClass::ContentChanged);
            let summary = format!("exec-point recheck denied: {:?}", class);
            self.close_operation(
                &operation_identity,
                &operation_id,
                Outcome::NotStarted,
                PairState::Paired,
                Some(&summary),
                Some(ErrorClass::PermissionDenied),
                None,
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

        let prepared = if rewind.is_none() {
            self.ask_person(prepared, &operation_id, &request_id)
                .await?
        } else {
            prepared
        };
        // Counted here, not in the finish: this is the number of side effects the turn
        // started, and a batch of N calls started N of them whatever their outcomes were.
        self.tool_executions += 1;
        Ok(CallDispatch::Started(Box::new(StartedCall {
            tool,
            descriptor,
            prepared,
            tool_context,
            operation_id,
            operation_identity,
            rewind,
            rewind_prepared,
        })))
    }

    /// Writes the result of one call whose side effect has run.
    ///
    /// Takes the execution as a value: in a batch it was produced by a future that ran while
    /// this session was writing somebody else's records, so nothing here may assume it is the
    /// most recent thing any tool did. Everything this half needs travels in [`StartedCall`].
    async fn finish_tool_call(
        &mut self,
        started: StartedCall,
        execution: ToolExecution,
    ) -> Result<(), LoopError> {
        let StartedCall {
            descriptor,
            prepared,
            operation_id,
            operation_identity,
            rewind,
            rewind_prepared,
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
        self.note_progress(&descriptor, &prepared, &execution);
        if let (Some(service), Some(document)) = (&rewind, rewind_prepared) {
            service
                .settle(&operation_identity, document, &execution)
                .map_err(|error| {
                    LoopError::Internal(format!("rewind settlement failed: {error}"))
                })?;
        }
        // Recorded from the harness's own read, not from what the tool or the model said
        // it wrote: an artifacts pass is only worth anything if the expectation it is
        // measured against is one this process established. Skipped entirely for a command
        // check, whose turn has no use for it and whose path must stay exactly as it was.
        if self.verification_is_artifacts() {
            self.record_turn_artifact(&descriptor, &prepared, &execution);
            self.record_execution_artifacts(&execution);
        }
        // A tool that read a picture stated the facts instead of the bytes (B12/F14). They
        // are collected once, here, where every execution already passes: the next request
        // is the first one allowed to carry them, and the result record below carries the
        // two digests so they can be checked after the turn is over.
        let media_facts = self.collect_read_media(&operation_id, &execution);

        let pair_state = if matches!(execution.outcome, Outcome::OutcomeUnknown) {
            self.side_effect_unknown = true;
            PairState::AuditOnly
        } else {
            PairState::Paired
        };
        if !execution.execution_quiescent {
            self.execution_quiescent = false;
        }
        // The bytes the tool recorded, landed once: above or below the inline budget the
        // blob is the durable copy, because `truncated` describes the *answer* the model
        // got, not the capture.
        let output_ref = match &execution.output {
            Some(bytes) => Some(self.store().put_blob(bytes)?),
            None => None,
        };
        // The digest on the result states which bytes those are, so it has to describe
        // the blob this store now holds rather than what a tool says about itself (D4.5-A4
        // — the field was `None` on every result before this). A tool whose own digest
        // disagrees is not believed: the recorded bytes are what a reader can check, so
        // their digest is the one the record carries, and the disagreement stays visible
        // as a fact of the turn instead of being smoothed over.
        let output_digest = match (&output_ref, &execution.output_digest) {
            (Some(reference), Some(claimed)) if claimed != &reference.digest => {
                Some(reference.digest.clone())
            }
            (Some(reference), _) => Some(reference.digest.clone()),
            (None, _) => None,
        };
        // The per-file summary, folded out of the scan the tool already made — not read
        // again from the tree. It is computed for every execution whose effect class can
        // change the workspace, whatever verification the turn declared: whether a goal
        // judges the file is a separate decision, but the durable record of what an
        // execution wrote does not depend on how it will be judged (W41 phase 1).
        let durable_artifacts =
            durable_artifact_summary(descriptor.effect_class, execution.details.as_ref());
        // The environment line the next request states is taken from the workspace, so a
        // call that could have changed the workspace makes it stale. Only those calls do:
        // a read-only round leaves the probe result valid, and re-probing it would buy a
        // subprocess and a changed line for a state that did not move.
        if descriptor.effect_class.can_change_workspace() {
            self.environment_stale = true;
        }
        self.close_operation(
            &operation_identity,
            &operation_id,
            execution.outcome,
            pair_state,
            Some(&execution.summary),
            execution.error_class,
            Some(execution.side_effect_started),
            execution.exit_code,
            output_ref,
            output_digest,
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
        Ok(())
    }

    /// Runs one call to completion: everything above the barrier, then the side effect, then
    /// its result.
    pub(super) async fn run_tool_call(&mut self, draft: &ToolCallDraft) -> Result<(), LoopError> {
        let cancel = self.control.cancel.clone();
        match self.begin_tool_call(draft).await? {
            CallDispatch::Settled => Ok(()),
            CallDispatch::Started(started) => {
                let display = Arc::clone(&self.control.display);
                let identity = started.operation_identity.clone();
                let name = started.descriptor.name.clone();
                let execution = with_progress(
                    display,
                    identity,
                    &name,
                    started
                        .tool
                        .execute(&started.prepared, started.tool_context.clone(), cancel),
                )
                .await;
                self.finish_tool_call(*started, execution).await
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
    ) -> Result<(), LoopError> {
        let cancel = self.control.cancel.clone();
        let mut started: Vec<Box<StartedCall>> = Vec::new();
        for (index, draft) in drafts.iter().enumerate() {
            // **Before** the barrier, not only after it. A stop that landed while the
            // previous call of this group was being prepared would otherwise let this call
            // run its permission evaluation, ask a person, and write an intent — all for a
            // turn that has already stopped. Checking here means the calls after the stop
            // are recorded as never started, which is what they are.
            if self.cancelled() {
                self.record_cancelled_calls(&drafts[index..]).await?;
                return Ok(());
            }
            if let CallDispatch::Started(call) = self.begin_tool_call(draft).await? {
                started.push(call);
            }
            if self.cancelled() {
                // The calls after this one never reached the barrier, and a call the model
                // asked for with no record at all is a reply the store reports as asking for
                // less than it did. They are recorded here, with the same shape a cancelled
                // serial call gets; the caller records whatever lies beyond this group.
                self.record_cancelled_calls(&drafts[index + 1..]).await?;
                break;
            }
        }
        match started.len() {
            0 => return Ok(()),
            1 => {
                let call = started.pop().expect("one started call");
                let display = Arc::clone(&self.control.display);
                let identity = call.operation_identity.clone();
                let name = call.descriptor.name.clone();
                let execution = with_progress(
                    display,
                    identity,
                    &name,
                    call.tool
                        .execute(&call.prepared, call.tool_context.clone(), cancel),
                )
                .await;
                return self.finish_tool_call(*call, execution).await;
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
                call.tool
                    .execute(&call.prepared, call.tool_context.clone(), cancel.clone()),
            )));
        }
        // Every future is driven to completion and the answers come back in call order, so
        // each result still belongs to the operation id its own records were written under.
        let executions = parallel::join_all(futures).await;
        for (call, execution) in started.into_iter().zip(executions) {
            self.finish_tool_call(*call, execution).await?;
        }
        Ok(())
    }

    /// Puts one question to the person, if this call has one, and hands the answer back.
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
    async fn ask_person(
        &mut self,
        prepared: PreparedCall,
        operation_id: &str,
        request_id: &str,
    ) -> Result<PreparedCall, LoopError> {
        let Some(question) = prepared.question.clone() else {
            return Ok(prepared);
        };
        let question_id = format!("question:{}", operation_id.trim_start_matches("operation:"));
        let key = question.identity();
        let operation_identity = self.identity.clone().with_operation(operation_id);
        if let Some(previous) = self.asked_questions.get(&key).cloned() {
            let answer = QuestionAnswer {
                status: QuestionStatus::Reused,
                ..previous
            };
            let payload = self.question_answered_payload(&question_id, operation_id, &answer);
            self.emit(Category::QuestionAnswered, &operation_identity, payload)
                .await?;
            let mut answered = prepared;
            answered.question = Some(question.with_answer(answer));
            return Ok(answered);
        }

        let asked_at = now_rfc3339_millis();
        let timeout_ms = self.runner.config.question_timeout_ms;
        let expires_at = in_millis(timeout_ms);
        let pending = self.question_pending_payload(
            &question_id,
            operation_id,
            request_id,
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
                request_id: request_id.to_string(),
                operation_id: operation_id.to_string(),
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

        let payload = self.question_answered_payload(&question_id, operation_id, &answer);
        self.emit(Category::QuestionAnswered, &operation_identity, payload)
            .await?;
        self.asked_questions.insert(key, answer.clone());
        let mut answered = prepared;
        answered.question = Some(question.with_answer(answer));
        Ok(answered)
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
            self.read_media.push(fact.clone());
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
        side_effect_started: Option<bool>,
        exit_code: Option<i64>,
        output_ref: Option<pet_kernel::BlobRef>,
        output_digest: Option<String>,
        unknown: bool,
        execution_quiescent: Option<bool>,
        truncated: Option<bool>,
        media: Option<&[ToolMediaFact]>,
        artifacts: Option<&ToolArtifactSummary>,
    ) -> Result<(), LoopError> {
        let result_payload = serde_json::to_value(ToolResultPayload {
            operation_id: operation_id.to_string(),
            outcome,
            pair_state,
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
        })
        .expect("payload serializes");
        // The digest of the result record this call is about to commit. It is taken
        // from the payload itself, so it is the same value a reader recomputes from
        // the durable row (canonicalization is order-independent and the store keeps
        // the payload verbatim) — and unlike reading it back off the published batch,
        // it cannot be missing when a fact needs it.
        let result_digest = payload_digest(&result_payload)
            .map_err(|error| LoopError::Internal(error.to_string()))?;
        let mut entries = vec![(Category::ToolResult, identity.clone(), result_payload)];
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
            // No `started` was ever written, so there is no transition to close;
            // leaving the operation at `intent` is the honest state.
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
        let projection = match (outcome, unknown) {
            (_, true) => Some((operation_id.to_owned(), OperationState::Unknown)),
            (Outcome::NotStarted, false) => None,
            _ => Some((operation_id.to_owned(), OperationState::Committed)),
        };
        self.emit_with_operation_projection(entries, projection)?;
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
        if outcome == Outcome::NotStarted {
            self.store().set_operation_state(
                identity,
                operation_id,
                OperationState::Intent,
                None,
            )?;
        }
        Ok(())
    }

    fn tool_context(&self, operation_id: &str, policy: &PolicyConfig) -> ToolContext {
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
        let reading = self.progress.record(&progress::StepOutcome {
            tool_name: &descriptor.name,
            arguments_digest: &prepared.arguments_digest,
            result_digest: &result_digest,
            read_only: descriptor.read_only,
            effective_progress,
            failure,
        });
        if reading.stall_steps == 0 {
            self.last_progress_at = Some(pet_kernel::time::now_epoch_millis() as u64);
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
