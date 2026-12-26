use std::collections::BTreeMap;

use crate::tasks::{ParentScope, SpawnRequest, TaskBudget, WorkspaceMode};
use pet_kernel::event::{Category, TerminalState};
use pet_kernel::{CancelToken, Identity};
use pet_loop::TurnReport;
use pet_store::tasks::{EvaluatorBinding, EvaluatorSettleOutcome, EvaluatorSettlement};
use pet_store::Store;
use serde_json::Value;

use super::acceptance::GoalJudge;
use super::evaluator::EvaluatorVerdict;
use super::runner::{goal_facts_digest, nobody_answered};
use super::{GoalRecord, GoalStatus, TurnObservation};
use crate::Harness;

/// One file the evaluator actually read, with the digest it read.
///
/// The acceptance that completes after this review has to verify the same bytes, and it has to
/// re-verify them *after* every later check ran: a pass over a version that no longer exists
/// vouches for nothing.
pub(super) struct ReviewedMaterial {
    pub(super) criterion_id: String,
    pub(super) path: String,
    pub(super) digest: String,
}

/// One file the review was built from, named together with the criterion that names it.
///
/// `digest` is the content hash the request read, or `None` for a declared file that could not
/// be read: "still missing" is a state the stagnation rule has to see, so the entry stays in
/// the question instead of disappearing from it.
pub(super) struct ProgressMaterial {
    pub(super) criterion_id: String,
    pub(super) path: String,
    pub(super) digest: Option<String>,
}

/// How the entry that asked for this review ends a goal whose turn was stopped before the
/// verdict could land.
///
/// The review does not own that decision: the goal runner and the ordinary parent turn cancel
/// the goal, while a page continuation pauses it, because a person can continue that page.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum ReviewStop {
    Cancel,
    Pause,
}

pub(super) struct ReviewRequest {
    pub(super) criterion_revision: u64,
    pub(super) count_turn: bool,
    /// What the independent evaluator decided about this review's subject.
    pub(super) verdict: EvaluatorVerdict,
    /// The turn this review judges. The goal service refuses a review whose parent is not the
    /// turn it is landing on: a verdict about another turn is about another turn's work.
    /// True when this review actually judged required machine-checkable material for the whole
    /// goal. A manual-only or check-only goal's review is advice and keeps the original contract.
    pub(super) coverage_judged: bool,
    pub(super) parent_turn_id: String,
    /// The workspace digest the caller measured for the turn this review belongs to. The goal
    /// service refuses a review when the tree it lands on no longer matches this measurement;
    /// the evaluator's own snapshot digest (the bytes its verdict read) travels inside its
    /// record and event, a different fact with a different spelling.
    pub(super) workspace_digest: String,
    /// The evaluator's own snapshot — the bytes its verdict read. Empty when no evaluation
    /// ran; the tree digest above and this fact are different and are spelled apart.
    pub(super) subject_digest: String,
    /// The material this review was built from, by criterion (see [`ProgressMaterial`]), and
    /// the pinned rubrics as `criterion:digest`. The fold turns them into the stagnation key —
    /// see [`ReviewRequest::progress_key`] for why it, and not the fold, owns that question.
    pub(super) progress_materials: Vec<ProgressMaterial>,
    pub(super) progress_rubrics: Vec<String>,
    /// Every file the evaluator was shown, by criterion. The acceptance that completes after
    /// this review has to verify the same bytes, before and after the deterministic checks.
    pub(super) reviewed_materials: Vec<ReviewedMaterial>,
    /// The parent turn's cancellation token. The review and the goal save its verdict decides
    /// are one ordered step, so a stop that lands before that save has to win over it.
    pub(super) cancel: CancelToken,
    /// The stop entry this review owns, held for its whole life.
    ///
    /// It must outlive `independent`'s return, because the slow deterministic checks run *after*
    /// the reviewer answers (`judge_observation`), and the claim is sealed by then: the registry
    /// is the only handle a stop can use. Dropping it before those checks made a real
    /// `Backend::cancel` return `NotAttached` while the check was still running.
    ///
    /// `None` only for a request built before any review work (the revision moved), where there
    /// is nothing to cancel.
    pub(super) registration: Option<crate::settlement::ReviewRegistration>,
    /// What a stop before that save does to the goal (see [`ReviewStop`]).
    pub(super) stopped: ReviewStop,
    /// True when the reviewer could not run at all (no school, no role, no buildable model).
    /// A goal that can never get a verdict must stop instead of buying turns that cannot
    /// change its answer.
    pub(super) reviewer_unavailable: bool,
    pub(super) evaluator_id: String,
    pub(super) evaluator_evidence_ref: String,
    pub(super) reason: Option<String>,
}

impl ReviewRequest {
    /// The stable identity of the question this review asked, for the stagnation rule.
    ///
    /// While a required criterion is still owed proof (`owed` is non-empty), that criterion's
    /// material is the question: only its bytes appearing or changing can change an answer the
    /// evaluator keeps refusing. Material answering a criterion this turn already proved is
    /// churn there — a producer rewriting it every turn is not progress, and a required file
    /// that stays missing keeps its criterion in `owed` so that churn cannot mask the stall.
    ///
    /// With nothing owed the whole deliverable is the question, and every file in it counts as
    /// it did before: a verdict about bytes that move is a verdict about new bytes.
    ///
    /// Not the workspace digest (it carries modification times, so rewriting the same bytes
    /// would look like progress) and not the snapshot digest (it names this turn's evidence
    /// references, which a fresh review record changes every turn). The fold appends the
    /// verdict, and owns the `owed` set because it is the one that judged this turn.
    pub(super) fn progress_key(&self, owed: &[String]) -> String {
        let owed_material = |criterion_id: &str| owed.iter().any(|id| id == criterion_id);
        let mut materials: Vec<String> = self
            .progress_materials
            .iter()
            .filter(|material| owed.is_empty() || owed_material(&material.criterion_id))
            .map(|material| match &material.digest {
                Some(digest) => format!("{}:{}", material.path, digest),
                None => format!("{}:<missing>", material.path),
            })
            .collect();
        materials.sort();
        let rubrics = self.progress_rubrics.join(",");
        format!("materials=[{}];rubrics=[{}]", materials.join(","), rubrics)
    }
}

fn task_parent_scope(
    harness: &Harness,
    identity: &Identity,
    parent_turn_id: &str,
) -> Result<ParentScope, String> {
    let pool_key = identity
        .turn_id
        .clone()
        .unwrap_or_else(|| format!("{}/{}", identity.session_id, identity.branch_id));
    let tasks = harness.tasks();
    let pool = tasks
        .pool(&pool_key)
        .ok_or_else(|| "parent task budget is unavailable".to_string())?;
    let request_bound = pool
        .lock()
        .map_err(|_| "parent task budget poisoned")?
        .bound();
    Ok(ParentScope {
        parent_turn_id: parent_turn_id.to_string(),
        parent_session_id: identity.session_id.clone(),
        depth: 0,
        workspace_root: harness.config().workspace.clone(),
        parent_scope_roots: Vec::new(),
        request_bound,
    })
}

fn evaluator_id(identity: &Identity, goal: &GoalRecord, revision: u64) -> String {
    format!(
        "evaluator:{}:{}:{}",
        identity.session_id, goal.goal_id, revision
    )
}

/// The material a review's binding names: the files it read, the rubric bytes it pinned, and the
/// evidence it was shown.
///
/// One construction for the reviewer spawn and for the closure a failed review owes. A failure
/// that named a different tuple would settle a row nobody wrote.
fn reviewer_artifact_refs(request: &super::evaluator::EvaluatorRequest) -> Vec<String> {
    request
        .artifacts
        .iter()
        .filter_map(|item| item.digest.clone())
        .chain(
            request
                .rubrics
                .iter()
                .map(|item| pet_kernel::canonical::sha256_digest(item.text.as_bytes())),
        )
        .chain(
            request
                .evidence
                .iter()
                .map(|item| item.evidence_ref.clone()),
        )
        .collect()
}

/// The binding a review of this request settles, named by the digest of its tuple.
fn reviewer_binding(
    request: &super::evaluator::EvaluatorRequest,
    criterion_revision: u64,
    workspace_digest: &str,
) -> Result<EvaluatorBinding, String> {
    let artifact_refs = reviewer_artifact_refs(request);
    let binding_id = pet_kernel::canonical::payload_digest(&serde_json::json!([
        request.parent_turn_id,
        request.goal_id,
        request.goal_revision,
        criterion_revision,
        workspace_digest,
        artifact_refs,
    ]))
    .map_err(|error| error.to_string())?;
    Ok(EvaluatorBinding {
        task_id: format!("evaluator:{}", &binding_id[7..31]),
        parent_turn_id: request.parent_turn_id.clone(),
        goal_id: request.goal_id.clone(),
        goal_revision: request.goal_revision,
        criterion_revision,
        workspace_digest: workspace_digest.to_string(),
        artifact_refs,
    })
}

/// What a review that already started owes if it fails: the request it was built from and the
/// binding tuple that names it.
///
/// Built before the review runs, so a failure that lands after the goal moved on still settles
/// *its* revision. The goal and workspace are not read again at that point: they answer a
/// different question by then. `independent_with` judges the very object it is handed, so the
/// capture, the reviewer's material and the row a spawn writes are one fact.
struct ReviewClosure {
    request: super::evaluator::EvaluatorRequest,
    binding: EvaluatorBinding,
}

impl ReviewClosure {
    fn new(
        request: super::evaluator::EvaluatorRequest,
        criterion_revision: u64,
        workspace_digest: &str,
    ) -> Result<ReviewClosure, String> {
        let binding = reviewer_binding(&request, criterion_revision, workspace_digest)?;
        Ok(ReviewClosure { request, binding })
    }
}

fn evaluator_instruction(
    request: &super::evaluator::EvaluatorRequest,
    criterion_revision: u64,
    material: &str,
) -> String {
    format!(
        "Return exactly one JSON object with verdict DONE, CONTINUE, or BLOCKED and a non-empty evidence string. The goal objective in the material is authoritative: the criteria may omit a required requirement, so do not claim DONE when a required requirement of the goal objective has no criterion or is not covered. Answer DONE only when the material proves every required criterion and every required goal requirement; answer CONTINUE for a confirmed required goal gap; answer BLOCKED when required evidence is missing. Optional suggestions and out-of-scope notes do not block DONE. Manual criteria remain the user's decision and never become DONE by your verdict. Do not claim DONE when required material is missing, truncated, or does not prove every required criterion. Read only the provided material.\n\nGoal: {}\nGoal revision: {}\nParent turn: {}\nCriterion revision: {}\nSubject digest: {}\nArtifact references: {}\n\nMaterial:\n{}",
        request.goal_id,
        request.goal_revision,
        request.parent_turn_id,
        criterion_revision,
        // The snapshot the evaluator itself reads, spelled as the record spells it. The tree
        // digest the verdict lands under is a different fact and is not part of this text.
        request.subject_digest,
        serde_json::to_string(&request.artifacts.iter().filter_map(|item| item.digest.as_ref()).collect::<Vec<_>>()).unwrap_or_default(),
        material,
    )
}

fn parse_child_answer(summary: &str) -> (EvaluatorVerdict, Option<String>) {
    let Ok(value) = serde_json::from_str::<Value>(summary) else {
        return (EvaluatorVerdict::Unknown, None);
    };
    let evidence = value["evidence"].as_str().map(str::to_string);
    let verdict = match value["verdict"].as_str().unwrap_or("") {
        "DONE" => EvaluatorVerdict::Pass,
        "CONTINUE" => EvaluatorVerdict::Fail,
        "BLOCKED" => EvaluatorVerdict::Unknown,
        _ => EvaluatorVerdict::Unknown,
    };
    (verdict, evidence)
}

fn child_verdict(verdict: EvaluatorVerdict) -> &'static str {
    match verdict {
        EvaluatorVerdict::Pass => "done",
        EvaluatorVerdict::Fail => "continue",
        EvaluatorVerdict::Unknown => "unknown",
    }
}

fn store_evaluator_record(
    store: &Store,
    request: &super::evaluator::EvaluatorRequest,
    verdict: &EvaluatorVerdict,
    reason: Option<&str>,
) -> Result<pet_store::BlobPut, String> {
    record_evaluator_evidence(store, &EvaluatorRecordFacts::of(request), verdict, reason)
}

/// The files the request was built from, with the criterion each one answers.
///
/// The one read of the request's material: the durable reviewed list (what a later attestation
/// and resume re-check) and the stagnation facts are both projections of it.
fn progress_materials(request: &super::evaluator::EvaluatorRequest) -> Vec<ProgressMaterial> {
    request
        .artifacts
        .iter()
        .map(|artifact| ProgressMaterial {
            criterion_id: artifact.criterion_id.clone(),
            path: artifact.path.clone(),
            digest: artifact.digest.clone(),
        })
        .collect()
}

/// The files the evaluator was shown, with the full-content digest each was read at.
fn reviewed_materials(request: &super::evaluator::EvaluatorRequest) -> Vec<ReviewedMaterial> {
    progress_materials(request)
        .into_iter()
        .filter_map(|material| {
            let ProgressMaterial {
                criterion_id,
                path,
                digest,
            } = material;
            digest.map(|digest| ReviewedMaterial {
                criterion_id,
                path,
                digest,
            })
        })
        .collect()
}

/// The pinned rubrics, as `criterion:digest`.
fn progress_rubrics(request: &super::evaluator::EvaluatorRequest) -> Vec<String> {
    let mut rubrics: Vec<String> = request
        .rubrics
        .iter()
        .map(|rubric| {
            format!(
                "{}:{}",
                rubric.criterion_id,
                pet_kernel::canonical::sha256_digest(rubric.text.as_bytes())
            )
        })
        .collect();
    rubrics.sort();
    rubrics
}

/// Records an `unknown` verdict on the binding this review would have used.
///
/// The one implementation for every "the review could not answer" path: missing material, a
/// cancelled turn, a refused spawn, and a goal that failed between its request and its fold.
/// A durable `unknown` is the closure each of them owes the goal.
fn settle_unknown(
    store: &Store,
    request: &super::evaluator::EvaluatorRequest,
    binding: &EvaluatorBinding,
    reason: &str,
) -> Result<String, String> {
    let evidence =
        store_evaluator_record(store, request, &EvaluatorVerdict::Unknown, Some(reason))?;
    let digest = evidence.digest().to_string();
    store
        .task_settle_unknown_evaluator(binding.clone(), digest.clone())
        .map_err(|error| error.to_string())?;
    evidence.adopt();
    Ok(digest)
}

/// The facts one evaluator evidence record states, and nothing the reviewer was shown.
///
/// One shape, two writers: the review's own settle paths and the guard that retires an abandoned
/// review. The guard outlives the request object, so the record is built from these facts.
struct EvaluatorRecordFacts {
    goal_id: String,
    goal_revision: u64,
    parent_turn_id: String,
    subject_digest: String,
    artifact_refs: Vec<String>,
}

impl EvaluatorRecordFacts {
    fn of(request: &super::evaluator::EvaluatorRequest) -> EvaluatorRecordFacts {
        EvaluatorRecordFacts {
            goal_id: request.goal_id.clone(),
            goal_revision: request.goal_revision,
            parent_turn_id: request.parent_turn_id.clone(),
            subject_digest: request.subject_digest.clone(),
            artifact_refs: request
                .artifacts
                .iter()
                .filter_map(|item| item.digest.clone())
                .collect(),
        }
    }
}

/// The record's shape, spelled once for both writers.
///
/// The landed bytes come back as their [`pet_store::BlobPut`]: the binding row that names this
/// digest is written by the caller, so only the caller knows when the reference is durable.
fn record_evaluator_evidence(
    store: &Store,
    facts: &EvaluatorRecordFacts,
    verdict: &EvaluatorVerdict,
    reason: Option<&str>,
) -> Result<pet_store::BlobPut, String> {
    let bytes = serde_json::to_vec(&serde_json::json!({
        "goalId": facts.goal_id,
        "goalRevision": facts.goal_revision,
        "criterionRevision": facts.goal_revision,
        "parentTurnId": facts.parent_turn_id,
        // The digest of the bytes the request read, not of the tree they sit in. The binding
        // that wraps this record carries the workspace digest under its own name.
        "subjectDigest": facts.subject_digest,
        "artifactRefs": facts.artifact_refs,
        "verdict": verdict.as_str(),
        "reason": reason,
    }))
    .map_err(|error| error.to_string())?;
    store
        .put_blob_owned(&bytes)
        .map_err(|error| error.to_string())
}

/// Why an abandoned review's binding is retired.
const ABANDONED_REVIEW: &str =
    "the review ended before its verdict was consumed; a late answer is not its result";

/// The reviewer a review successfully spawned, and the binding that owes its verdict.
///
/// Armed only once `spawn_evaluator` answered with a real task id, and disarmed as soon as the
/// verdict (or the refusal) is written. Every other exit — a `?` on a store read, a panic, or a
/// dropped parent future (the public `run_goal`) — reaches `Drop`, which stops the child and
/// retires **this attempt's** pending binding as unknown. A binding somebody else already settled
/// is left exactly as it is: the store compares the whole row before it writes.
struct EvaluatorBindingLifetime {
    tasks: std::sync::Arc<crate::tasks::TaskService>,
    store: Store,
    facts: EvaluatorRecordFacts,
    binding: EvaluatorBinding,
    parent_session_id: String,
    armed: bool,
}

impl EvaluatorBindingLifetime {
    fn new(
        tasks: std::sync::Arc<crate::tasks::TaskService>,
        store: Store,
        facts: EvaluatorRecordFacts,
        binding: EvaluatorBinding,
        parent_session_id: String,
    ) -> EvaluatorBindingLifetime {
        EvaluatorBindingLifetime {
            tasks,
            store,
            facts,
            binding,
            parent_session_id,
            armed: true,
        }
    }

    /// The verdict is on record: neither the child nor the binding is this guard's any more.
    fn disarm(&mut self) {
        self.armed = false;
    }
}

impl Drop for EvaluatorBindingLifetime {
    fn drop(&mut self) {
        if !self.armed {
            return;
        }
        // Stop the child. With no runtime nothing can be spawned — and the binding is still
        // retired below, because this process will never consume that verdict either.
        if let Ok(handle) = tokio::runtime::Handle::try_current() {
            let tasks = std::sync::Arc::clone(&self.tasks);
            let parent_turn_id = self.binding.parent_turn_id.clone();
            let parent_session_id = self.parent_session_id.clone();
            let task_id = self.binding.task_id.clone();
            handle.spawn(async move {
                let _ = tasks
                    .cancel_child(
                        &parent_turn_id,
                        &parent_session_id,
                        &task_id,
                        ABANDONED_REVIEW,
                    )
                    .await;
            });
        }
        match record_evaluator_evidence(
            &self.store,
            &self.facts,
            &EvaluatorVerdict::Unknown,
            Some(ABANDONED_REVIEW),
        ) {
            Ok(evidence) => {
                if let Err(error) = self.store.task_settle_unknown_evaluator(
                    self.binding.clone(),
                    evidence.digest().to_string(),
                ) {
                    eprintln!(
                        "pet-harness: abandoned review {} not retired: {error}",
                        self.binding.task_id
                    );
                }
                // The binding row was written (or refused): this claim has nothing left to wait
                // for, and dropping it here is the release either way.
                evidence.adopt();
            }
            Err(error) => eprintln!(
                "pet-harness: abandoned review {} has no record: {error}",
                self.binding.task_id
            ),
        }
    }
}

/// Runs the independent evaluator for a review a turn asked for, and packages its verdict.
///
/// This is the one place the three review paths (a goal attempt, a goal conversation, an
/// ordinary turn) call the evaluator, so the request they judge with cannot drift apart. A
/// request whose revision no longer matches the goal is not evaluated: the goal service would
/// refuse it anyway, and spending a model call to learn that is waste. The returned request
/// carries `unknown` in that case, so the refusal still happens for the stated reason.
/// One review request: what is judged, at which revision, by which turn, and how the entry
/// that asked for it handles a stop.
///
/// A struct rather than ten positional arguments: `count_turn`, `judge` and `stopped` are all
/// small enums or booleans, and a caller that swapped two of them would still compile.
pub(super) struct ReviewAsk<'a> {
    pub(super) goal: &'a GoalRecord,
    pub(super) criterion_revision: u64,
    pub(super) parent_turn_id: &'a str,
    pub(super) count_turn: bool,
    pub(super) judge: GoalJudge,
    pub(super) cancel: CancelToken,
    pub(super) stopped: ReviewStop,
}

pub(super) async fn independent(
    harness: &Harness,
    identity: &Identity,
    workspace_digest: &str,
    ask: ReviewAsk<'_>,
) -> Result<ReviewRequest, String> {
    independent_with(harness, identity, workspace_digest, ask, None).await
}

/// [`independent`], judging the request and binding it is handed.
///
/// `captured` is the one caller that had to read the material before the review started
/// (`review_one`, which owes a durable closure if the review fails). Handing that same object in
/// is what keeps the capture and the reviewer's material one fact: a second `request_for` here
/// would read whatever the tree held a moment later.
async fn independent_with(
    harness: &Harness,
    identity: &Identity,
    workspace_digest: &str,
    ask: ReviewAsk<'_>,
    captured: Option<&ReviewClosure>,
) -> Result<ReviewRequest, String> {
    let ReviewAsk {
        goal,
        criterion_revision,
        parent_turn_id,
        count_turn,
        judge,
        cancel,
        stopped,
    } = ask;
    if criterion_revision != goal.revision {
        return Ok(ReviewRequest {
            criterion_revision,
            count_turn,
            verdict: EvaluatorVerdict::Unknown,
            coverage_judged: false,
            parent_turn_id: parent_turn_id.to_string(),
            workspace_digest: workspace_digest.to_string(),
            subject_digest: String::new(),
            progress_materials: Vec::new(),
            progress_rubrics: Vec::new(),
            reviewed_materials: Vec::new(),
            cancel,
            registration: None,
            stopped,
            reviewer_unavailable: false,
            evaluator_id: String::new(),
            evaluator_evidence_ref: String::new(),
            reason: Some("the goal revision changed before the evaluation ran".into()),
        });
    }
    let store = harness.store();
    let workspace = &harness.config().workspace;
    let owned;
    let closure: &ReviewClosure = match captured {
        Some(closure) => closure,
        None => {
            owned = ReviewClosure::new(
                super::evaluator::request_for(store, goal, parent_turn_id, workspace),
                criterion_revision,
                workspace_digest,
            )?;
            &owned
        }
    };
    // The capture and the review answer the same question; a tuple that drifted would settle a
    // row for material nobody reviewed.
    debug_assert_eq!(closure.binding.parent_turn_id.as_str(), parent_turn_id);
    debug_assert_eq!(closure.binding.goal_id.as_str(), goal.goal_id.as_str());
    debug_assert_eq!(closure.binding.goal_revision, goal.revision);
    debug_assert_eq!(closure.binding.criterion_revision, criterion_revision);
    debug_assert_eq!(closure.binding.workspace_digest.as_str(), workspace_digest);
    debug_assert_eq!(closure.request.goal_revision, goal.revision);
    debug_assert_eq!(closure.request.parent_turn_id.as_str(), parent_turn_id);
    let request = &closure.request;
    let binding = &closure.binding;
    let coverage_judged = super::evaluator::judges_required_coverage(&goal.acceptance, request);
    let reviewed = reviewed_materials(request);
    let material_facts = progress_materials(request);
    let rubric_facts = progress_rubrics(request);
    // The turn's terminal is sealed (and its claim may be gone) while this review runs, so the
    // review itself is what a stop has to reach. One registration for both judges: the local
    // evaluator is a model call too.
    let registered = harness.inner.settlement.register_review(
        &format!("{}:{}", identity.session_id, identity.branch_id),
        parent_turn_id,
        cancel.clone(),
    );
    // Set only by the evaluator arm's refusal path: the reviewer could not run at all.
    let mut reviewer_unavailable = false;
    let (verdict, evaluator_id, evidence_ref, reason) = match judge {
        GoalJudge::Local => {
            let outcome = super::evaluator::evaluate_with_budget(
                harness.inner.provider.as_ref(),
                store,
                identity,
                request,
                workspace,
                cancel.clone(),
                &harness.config().review_budget,
            )
            .await
            .map_err(|error| error.to_string())?;
            (
                outcome.record.verdict,
                outcome.record.evaluator_id,
                outcome.evidence_ref,
                outcome.record.reason,
            )
        }
        GoalJudge::Evaluator => {
            let material = super::evaluator::render_material(request);
            // One rule for "the material does not prove a required criterion", shared with the
            // in-process evaluator: an artifact with no digest (unreadable), a file or rubric
            // clipped at a bound, and a rubric whose bytes do not hash to the pin. A required
            // artifact whose digest is missing is `unknown` here, before any reviewer is asked:
            // a reviewer shown an empty file cannot vouch for it.
            let unproven = super::evaluator::unproven_criteria(request);
            let artifact_refs = binding.artifact_refs.clone();
            if let Some(existing) = store
                .task_evaluator_binding_for(
                    parent_turn_id,
                    &goal.goal_id,
                    goal.revision,
                    criterion_revision,
                    workspace_digest,
                    &artifact_refs,
                )
                .map_err(|error| error.to_string())?
            {
                let verdict = match existing.verdict.as_deref() {
                    Some("done") => EvaluatorVerdict::Pass,
                    Some("continue") => EvaluatorVerdict::Fail,
                    _ => EvaluatorVerdict::Unknown,
                };
                let evidence_ref = existing.evidence_ref.unwrap_or_default();
                // The row may be pending (an attempt that never settled) or settled; they are
                // different facts and the reason must not call a pending row "settled".
                let reason = (verdict == EvaluatorVerdict::Unknown).then(|| {
                    if existing.state == "settled" {
                        "a previous evaluator attempt for this material settled inconclusive"
                            .to_string()
                    } else {
                        "this material already has an unsettled evaluator attempt; its answer is not on record"
                            .to_string()
                    }
                });
                return Ok(ReviewRequest {
                    criterion_revision,
                    count_turn,
                    verdict,
                    coverage_judged,
                    parent_turn_id: parent_turn_id.to_string(),
                    workspace_digest: workspace_digest.to_string(),
                    subject_digest: request.subject_digest.clone(),
                    progress_materials: material_facts,
                    progress_rubrics: rubric_facts,
                    reviewed_materials: reviewed,
                    cancel,
                    registration: Some(registered),
                    stopped,
                    reviewer_unavailable: false,
                    evaluator_id: evaluator_id(identity, goal, criterion_revision),
                    evaluator_evidence_ref: evidence_ref,
                    reason,
                });
            }
            let task_parent = task_parent_scope(harness, identity, parent_turn_id)?;
            let mut verdict = EvaluatorVerdict::Unknown;
            let evaluator_id = evaluator_id(identity, goal, criterion_revision);
            let mut reason = None;
            let mut evidence_ref;
            if !unproven.is_empty() || cancel.is_cancelled() {
                reason = Some(if !unproven.is_empty() {
                    format!(
                        "required evaluator material is missing or incomplete: {}",
                        unproven.join(", ")
                    )
                } else {
                    "parent turn was cancelled before evaluator spawn".to_string()
                });
                evidence_ref = settle_unknown(
                    store,
                    request,
                    binding,
                    reason.as_deref().unwrap_or_default(),
                )?;
            } else {
                let instruction =
                    evaluator_instruction(request, criterion_revision, &material.text);
                let review_budget = &harness.config().review_budget;
                let task = SpawnRequest {
                    task: instruction,
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: request
                        .artifacts
                        .iter()
                        .map(|item| item.path.clone())
                        .collect(),
                    // No fixed wall clock: unstated (`0`) means the child keeps working while
                    // it makes progress, and an explicit configured deadline is the only
                    // absolute backstop. The child loop keeps its own stream-idle watch.
                    budget: TaskBudget {
                        model_requests: 1,
                        wall_clock_ms: review_budget.deadline_ms.unwrap_or(0),
                        tool_seconds: 30,
                    },
                    deadline_ms: review_budget.deadline_ms,
                    role_id: Some("reviewer".into()),
                    detach: false,
                    origin: Default::default(),
                };
                let tasks = harness.tasks();
                let mut spawn_binding = binding.clone();
                spawn_binding.task_id.clear();
                match tasks
                    .spawn_evaluator(&task_parent, task, spawn_binding)
                    .await
                {
                    Ok(receipt) => {
                        // The reviewer exists now: from here to the settlement below, every exit
                        // that is not a completed verdict owes a stop and an unknown binding.
                        let mut lifetime = EvaluatorBindingLifetime::new(
                            harness.tasks(),
                            store.clone(),
                            EvaluatorRecordFacts::of(request),
                            EvaluatorBinding {
                                task_id: receipt.task_id.clone(),
                                ..binding.clone()
                            },
                            task_parent.parent_session_id.clone(),
                        );
                        #[cfg(debug_assertions)]
                        crate::settlement::test_boundary::panic_at("review", identity);
                        // The parent's stop is checked before the child's answer on purpose:
                        // `biased` makes a cancellation that is already signalled win over a
                        // result that is also ready, so a stop never turns into a completion.
                        let child = tokio::select! {
                            biased;
                            _ = cancel.cancelled() => {
                                // The parent's stop cascades into the reviewer: cancel the child
                                // and wait for the service to prove it stopped (bounded, and it
                                // records the truth when the child will not). The fold below
                                // then runs over a stopped child, so a cancelled turn cannot
                                // leave a reviewer working after it.
                                let _ = tasks
                                    .cancel_child(
                                        &task_parent.parent_turn_id,
                                        &task_parent.parent_session_id,
                                        &receipt.task_id,
                                        "parent turn cancelled",
                                    )
                                    .await;
                                None
                            }
                            result = tasks.wait_evaluator(&receipt.task_id) => result.ok(),
                        };
                        if let Some(child) = child {
                            let persisted = store
                                .task_evaluator_bindings(parent_turn_id)
                                .map_err(|error| error.to_string())?
                                .into_iter()
                                .find(|row| row.task_id == receipt.task_id);
                            let binding_matches = persisted.as_ref().is_some_and(|row| {
                                row.state == "pending"
                                    && row.goal_id == goal.goal_id
                                    && row.goal_revision == goal.revision
                                    && row.criterion_revision == criterion_revision
                                    && row.parent_turn_id == parent_turn_id
                                    && row.workspace_digest == workspace_digest
                                    && row.artifact_refs == artifact_refs
                            });
                            let (answer, evaluator_evidence) = parse_child_answer(&child.summary);
                            // The verdict is a claim about the bytes the request read. If those
                            // bytes moved while the reviewer was answering, this answer is about
                            // a version that no longer exists and cannot complete the goal.
                            let superseded =
                                super::evaluator::changed_artifacts(request, workspace);
                            verdict = if binding_matches
                                && child.kind == crate::tasks::ResultKind::Committed
                                && child.verification_state
                                    != crate::tasks::VerificationState::Inconclusive
                                && evaluator_evidence
                                    .as_deref()
                                    .is_some_and(|text| !text.trim().is_empty())
                            {
                                answer
                            } else {
                                EvaluatorVerdict::Unknown
                            };
                            if !superseded.is_empty() {
                                verdict = EvaluatorVerdict::Unknown;
                                reason = Some(format!(
                                    "{}: {} changed while the evaluation ran",
                                    super::evaluator::UNKNOWN_SUPERSEDED,
                                    superseded.join(", ")
                                ));
                            } else if verdict == EvaluatorVerdict::Unknown {
                                reason = Some(
                                    "reviewer child did not produce a complete, bound verdict"
                                        .into(),
                                );
                            }
                            // A stop that landed while the reviewer was answering wins as well:
                            // the verdict is submitted below, but the goal must not complete.
                            if cancel.is_cancelled() {
                                verdict = EvaluatorVerdict::Unknown;
                                reason = Some(super::evaluator::UNKNOWN_CANCELLED.into());
                            }
                            // Both digests stay claimed until `task_settle_evaluator` writes the
                            // row that names them: the child's evidence bytes and the record
                            // that points at them are one fact split over two blobs.
                            let evidence_put = match evaluator_evidence
                                .as_deref()
                                .filter(|text| !text.trim().is_empty())
                            {
                                Some(text) => Some(
                                    store
                                        .put_blob_owned(text.as_bytes())
                                        .map_err(|error| error.to_string())?,
                                ),
                                None => None,
                            };
                            let evidence_blob = evidence_put
                                .as_ref()
                                .map(|put| put.digest().to_string())
                                .unwrap_or_default();
                            let ref_bytes = serde_json::to_vec(&serde_json::json!({
                                "goalId": goal.goal_id,
                                "goalRevision": goal.revision,
                                "criterionRevision": criterion_revision,
                                "parentTurnId": parent_turn_id,
                                // Two facts, two names: the tree the verdict was landed under,
                                // and the bytes the evaluator itself read.
                                "workspaceDigest": workspace_digest,
                                "subjectDigest": request.subject_digest,
                                "artifactRefs": artifact_refs,
                                "verdict": verdict.as_str(),
                                "childTaskId": receipt.task_id,
                                "childSessionId": child.child_session_id,
                                "childResultRef": child.result_ref,
                                "evaluatorEvidenceRef": evidence_blob,
                            }))
                            .map_err(|error| error.to_string())?;
                            let blob = store
                                .put_blob_owned(&ref_bytes)
                                .map_err(|error| error.to_string())?;
                            evidence_ref = blob.digest().to_string();
                            let settlement = EvaluatorSettlement {
                                task_id: receipt.task_id,
                                parent_turn_id: parent_turn_id.to_string(),
                                goal_id: goal.goal_id.clone(),
                                goal_revision: goal.revision,
                                criterion_revision,
                                workspace_digest: workspace_digest.to_string(),
                                artifact_refs,
                                verdict: child_verdict(verdict).to_string(),
                                evidence_ref: evidence_ref.clone(),
                            };
                            match store
                                .task_settle_evaluator(settlement)
                                .map_err(|error| error.to_string())?
                            {
                                EvaluatorSettleOutcome::Written
                                | EvaluatorSettleOutcome::Duplicate => {}
                                EvaluatorSettleOutcome::Mismatch => {
                                    verdict = EvaluatorVerdict::Unknown;
                                    reason = Some("evaluator child result binding mismatch".into());
                                }
                            }
                            // The binding row exists and names `evidence_ref` (or refused this
                            // verdict for good, leaving it unreferenced): either way the put's
                            // claim has no further commit to wait for.
                            blob.adopt();
                            if let Some(put) = evidence_put {
                                put.adopt();
                            }
                            // The verdict is on record (or refused for good): the guard must not
                            // retire it afterwards.
                            lifetime.disarm();
                        } else {
                            reason = Some("reviewer child was cancelled or did not settle".into());
                            let evidence = store_evaluator_record(
                                store,
                                request,
                                &verdict,
                                reason.as_deref(),
                            )?;
                            evidence_ref = evidence.digest().to_string();
                            // A cancelled review is settled as unknown now, not left pending:
                            // the child may still land its verdict, and a pending binding would
                            // let that late answer become this review's result after the parent
                            // had already cancelled it. Once settled, a late result can only be
                            // a duplicate or a mismatch — never a verdict.
                            let settlement = EvaluatorSettlement {
                                task_id: receipt.task_id,
                                parent_turn_id: parent_turn_id.to_string(),
                                goal_id: goal.goal_id.clone(),
                                goal_revision: goal.revision,
                                criterion_revision,
                                workspace_digest: workspace_digest.to_string(),
                                artifact_refs: artifact_refs.clone(),
                                verdict: child_verdict(EvaluatorVerdict::Unknown).to_string(),
                                evidence_ref: evidence_ref.clone(),
                            };
                            if store
                                .task_settle_evaluator(settlement)
                                .map_err(|error| error.to_string())?
                                == EvaluatorSettleOutcome::Mismatch
                            {
                                reason = Some(
                                    "a cancelled review could not be settled: its binding no longer matches"
                                        .into(),
                                );
                            }
                            // The binding row names this digest (or refused it for good).
                            evidence.adopt();
                            // The cancelled review is settled as unknown here; the guard's
                            // retirement would be a second write about the same fact.
                            lifetime.disarm();
                        }
                    }
                    Err(error) => {
                        // A refused spawn (the fish school is off, the reviewer role is not
                        // configured, the child cap is full) is an `unknown` verdict, and it is
                        // recorded on the same durable binding a spawn would have used. Written
                        // only as a blob, the refusal would leave nothing for a re-entry to
                        // find, and the same turn could spawn again.
                        //
                        // "Unavailable" is narrower than "refused": a missing school, role or
                        // buildable model will not change by buying another turn, while a full
                        // child cap or a finished turn may. Only the first kind may pause a goal.
                        reviewer_unavailable = matches!(
                            &error,
                            crate::tasks::TaskError::SubtasksOff
                                | crate::tasks::TaskError::DepthExhausted { .. }
                                | crate::tasks::TaskError::RoleNotAvailable { .. }
                                | crate::tasks::TaskError::RoleUnbuildable { .. }
                                | crate::tasks::TaskError::DetachNotAuthorized
                        );
                        reason = Some(format!("reviewer child unavailable: {error}"));
                        let evidence =
                            store_evaluator_record(store, request, &verdict, reason.as_deref())?;
                        evidence_ref = evidence.digest().to_string();
                        // Only a binding that matches this review exactly may be read back.
                        // A row for the same turn and revision but different material is a
                        // different question; borrowing its DONE is the cross-subject reuse
                        // this branch used to allow.
                        let exact = recorded_verdict(store, binding)?;
                        match store
                            .task_settle_unknown_evaluator(binding.clone(), evidence_ref.clone())
                        {
                            Ok(EvaluatorSettleOutcome::Written)
                            | Ok(EvaluatorSettleOutcome::Duplicate) => {}
                            Ok(EvaluatorSettleOutcome::Mismatch) => {
                                if let Some((recorded, recorded_ref)) = exact {
                                    verdict = recorded;
                                    evidence_ref = recorded_ref;
                                    reason = Some(
                                        "an earlier attempt for this exact review settled; its verdict is the one on record"
                                            .into(),
                                    );
                                }
                                // No exact match: the refusal stays `unknown`. A conflicting
                                // row describes other material, and this goal must wait for a
                                // verdict about its own.
                            }
                            Err(conflict) => {
                                if let Some((recorded, recorded_ref)) = exact {
                                    verdict = recorded;
                                    evidence_ref = recorded_ref;
                                    reason = Some(
                                        "an earlier attempt for this exact review settled; its verdict is the one on record"
                                            .into(),
                                    );
                                } else {
                                    reason = Some(format!(
                                        "reviewer child unavailable and the refusal could not be recorded on a binding for this material: {conflict}"
                                    ));
                                }
                            }
                        }
                        // The binding row names this digest, or the refusal above left it
                        // unreferenced; either way the claim ends here.
                        evidence.adopt();
                    }
                }
            }
            (verdict, evaluator_id, evidence_ref, reason)
        }
    };
    Ok(ReviewRequest {
        criterion_revision,
        count_turn,
        verdict,
        coverage_judged,
        parent_turn_id: parent_turn_id.to_string(),
        workspace_digest: workspace_digest.to_string(),
        subject_digest: request.subject_digest.clone(),
        progress_materials: material_facts,
        progress_rubrics: rubric_facts,
        reviewed_materials: reviewed,
        cancel,
        registration: Some(registered),
        stopped,
        reviewer_unavailable,
        evaluator_id,
        evaluator_evidence_ref: evidence_ref,
        reason,
    })
}

/// The settled binding that describes exactly this review, if one exists.
///
/// Matching is on **every** field a binding records — the parent turn, the goal and its
/// revision, the criterion revision, the workspace digest and the artifact reference list — and
/// only on a settled row. A row for the same turn and revision but different material is a
/// different question, and reading its verdict back is the cross-subject reuse this lookup must
/// never allow; a pending row has not answered anything yet.
fn recorded_verdict(
    store: &Store,
    binding: &EvaluatorBinding,
) -> Result<Option<(EvaluatorVerdict, String)>, String> {
    let rows = store
        .task_evaluator_bindings(&binding.parent_turn_id)
        .map_err(|error| error.to_string())?;
    Ok(rows
        .into_iter()
        .find(|row| {
            row.state == "settled"
                && row.parent_turn_id == binding.parent_turn_id
                && row.goal_id == binding.goal_id
                && row.goal_revision == binding.goal_revision
                && row.criterion_revision == binding.criterion_revision
                && row.workspace_digest == binding.workspace_digest
                && row.artifact_refs == binding.artifact_refs
        })
        .map(|row| {
            let verdict = match row.verdict.as_deref() {
                Some("done") => EvaluatorVerdict::Pass,
                Some("continue") => EvaluatorVerdict::Fail,
                _ => EvaluatorVerdict::Unknown,
            };
            (verdict, row.evidence_ref.unwrap_or_default())
        }))
}

/// How one `goal.update` result failed to state its review request.
///
/// The three are kept apart because they send a reader to three different records: a missing
/// output reference is a defect of the result row, an unreadable one is a blob the store cannot
/// serve, and a non-JSON one is a blob whose bytes are wrong.
#[derive(Clone, Copy, Debug)]
enum DiscoveryDefect {
    /// The result says `succeeded` and names no output at all.
    Missing,
    /// The result names output the store cannot read back.
    Unreadable,
    /// The result's bytes are not JSON, so no `reviewRequested` can be read from them.
    NotJson,
}

impl DiscoveryDefect {
    /// The stable name the audit row carries, so the three are distinguishable without
    /// parsing a sentence.
    fn as_str(self) -> &'static str {
        match self {
            DiscoveryDefect::Missing => "outputMissing",
            DiscoveryDefect::Unreadable => "outputUnreadable",
            DiscoveryDefect::NotJson => "outputNotJson",
        }
    }
}

/// One `goal.update` result whose review request could not be read.
///
/// `goal_id` is the goal the call's own arguments named, when that record could still be read:
/// the result is the record that failed, so the call is the only durable statement of which
/// goal the answer was about. `None` leaves the diagnostic at turn level, which is still a fact
/// worth keeping.
#[derive(Debug)]
struct DiscoveryFailure {
    operation: String,
    goal_id: Option<String>,
    defect: DiscoveryDefect,
    /// The store's own words about the failed read; empty when there were none.
    detail: String,
}

impl DiscoveryFailure {
    /// The one sentence the review phase reports for this failure.
    fn message(&self) -> String {
        match self.defect {
            DiscoveryDefect::Missing => format!(
                "operation {} succeeded with no output reference to read",
                self.operation
            ),
            DiscoveryDefect::Unreadable => format!(
                "operation {} names output that cannot be read: {}",
                self.operation, self.detail
            ),
            DiscoveryDefect::NotJson => format!(
                "operation {} answered with output that is not JSON: {}",
                self.operation, self.detail
            ),
        }
    }
}

/// The goal id a `goal.update` call named, when its arguments record can still be read.
///
/// Best effort by design: the point of the caller is a result whose own record is broken, and
/// an arguments record that is broken too must not turn "the diagnostic is turn-level" into
/// "there is no diagnostic".
fn requested_goal(store: &Store, arguments: Option<&str>) -> Option<String> {
    let digest = arguments?;
    let bytes = store.get_blob(digest).ok()?;
    let value: Value = serde_json::from_slice(&bytes).ok()?;
    value["goalId"].as_str().map(str::to_owned)
}

/// The review requests one turn's durable records carry, keyed by goal id, together with a
/// record for every `goal.update` result whose request could not be read.
///
/// This is the only reader of the `reviewRequested` answer: `requests` applies the finished
/// turn's own gates before calling it, and the terminal sink calls it to decide whether this
/// turn's child sweep must wait for the reviews (see `Harness::observe_claim_event`). Sharing
/// the parse is what keeps "the turn asked for a review" one fact in both places.
///
/// A result that names no output, whose blob is missing, or whose bytes are not JSON is a fact
/// about that one operation. It is collected and reported, and the turn's other requests are
/// still read: one broken record must not silently drop every review the turn asked for.
fn reviews_asked_collecting(
    store: &Store,
    identity: &Identity,
    turn_id: &str,
) -> Result<(BTreeMap<String, u64>, Vec<DiscoveryFailure>), String> {
    let mut requests = BTreeMap::new();
    let mut failures = Vec::new();
    let events = |category| {
        store
            .read_published_turn_events(identity, turn_id, category)
            .map_err(|error| error.to_string())
    };
    // The call's arguments are the only durable statement of which goal an answer was about,
    // so they are kept beside the operation id for the failure path to read.
    let mut operations: BTreeMap<String, Option<String>> = BTreeMap::new();
    for call in events(Category::ToolCall)?
        .into_iter()
        .filter(|call| call.payload["toolName"] == "goal.update")
    {
        let Some(operation) = call.payload["operationId"].as_str() else {
            continue;
        };
        operations.insert(
            operation.to_string(),
            call.payload["argumentsRef"]["digest"]
                .as_str()
                .map(str::to_owned),
        );
    }
    if operations.is_empty() {
        return Ok((requests, failures));
    }
    for event in events(Category::ToolResult)? {
        let operation = event.payload["operationId"].as_str().unwrap_or_default();
        if event.payload["outcome"] != "succeeded" {
            continue;
        }
        let Some(arguments) = operations.get(operation) else {
            continue;
        };
        let failure = |defect, detail| DiscoveryFailure {
            operation: operation.to_string(),
            goal_id: requested_goal(store, arguments.as_deref()),
            defect,
            detail,
        };
        let Some(reference) = event.payload["outputRef"]["digest"].as_str() else {
            failures.push(failure(DiscoveryDefect::Missing, String::new()));
            continue;
        };
        let bytes = match store.get_blob(reference) {
            Ok(bytes) => bytes,
            Err(error) => {
                failures.push(failure(DiscoveryDefect::Unreadable, error.to_string()));
                continue;
            }
        };
        let value: Value = match serde_json::from_slice(&bytes) {
            Ok(value) => value,
            Err(error) => {
                failures.push(failure(DiscoveryDefect::NotJson, error.to_string()));
                continue;
            }
        };
        if value["reviewRequested"] == true {
            if let (Some(id), Some(revision)) = (
                value["goalId"].as_str(),
                value["criterionRevision"].as_u64(),
            ) {
                requests.insert(id.into(), revision);
            }
        }
    }
    Ok((requests, failures))
}

/// [`reviews_asked_collecting`] for the single-request readers, which stop at the first
/// unreadable result.
///
/// The rows are filed before the refusal: a fold that aborts on an unreadable request is
/// exactly the case where the goal's card never gets updated, and the turn must still be able
/// to say what it could not read.
fn reviews_asked(
    store: &Store,
    identity: &Identity,
    turn_id: &str,
) -> Result<BTreeMap<String, u64>, String> {
    let (requests, failures) = reviews_asked_collecting(store, identity, turn_id)?;
    match failures.first() {
        Some(failure) => {
            audit_discovery_failures(store, turn_id, &failures);
            Err(failure.message())
        }
        None => Ok(requests),
    }
}

/// Whether a finished turn is in a state where the reviews it asked for are due.
fn reviews_due(report: &TurnReport) -> bool {
    report.execution_quiescent
        && !report.side_effect_unknown
        && matches!(
            report.terminal_state,
            TerminalState::Completed | TerminalState::DeliveredUnverified
        )
}

/// The reviews a finished turn asked for, gated on the turn having landed cleanly.
pub(super) fn requests(
    store: &Store,
    identity: &Identity,
    report: &TurnReport,
) -> Result<BTreeMap<String, u64>, String> {
    if !reviews_due(report) {
        return Ok(BTreeMap::new());
    }
    reviews_asked(store, identity, &report.turn_id)
}

/// [`requests`] with every unreadable result reported instead of aborting the sweep.
fn requests_collecting(
    store: &Store,
    identity: &Identity,
    report: &TurnReport,
) -> Result<(BTreeMap<String, u64>, Vec<DiscoveryFailure>), String> {
    if !reviews_due(report) {
        return Ok((BTreeMap::new(), Vec::new()));
    }
    reviews_asked_collecting(store, identity, &report.turn_id)
}

pub(crate) async fn finish_parent(
    harness: &Harness,
    identity: &Identity,
    report: &TurnReport,
    cancel: CancelToken,
) -> Result<(), String> {
    // The turn's own token, captured **before** its terminal was published.
    //
    // Not a lookup of the claim: once the terminal settles, the claim may be gone or replaced by
    // the next turn on the same branch, and a lookup would then hand this review a token nobody
    // can signal (or, worse, follow the branch into a newer turn). The caller holds the token it
    // installed, so the review inherits exactly the stop that belongs to this turn.
    //
    // The turn's finishing sweep is not this function's: the entry that ran the turn owns it
    // (`Settlement::OrdinaryTurnLifetime`), because this function is skipped on an error path and
    // a sweep that only exists on the happy path leaks the turn's children.
    run_reviews(harness, identity, report, cancel).await
}

/// The audit kind one unreadable review request is filed under (`Store::audit`).
///
/// The row is a diagnostic about a request that could not be read, never a second copy of the
/// review that request asked for: `turn_review` remains that record.
const REVIEW_DISCOVERY_AUDIT_KIND: &str = "turn_review_unreadable";

/// What a goal card says when its turn's review request could not be read.
const REVIEW_UNREADABLE_NEXT_ACTION: &str =
    "this turn's review request could not be read; the goal is still open, inspect the recorded turn";

/// Files one durable audit row per unreadable review request: the diagnostic half, written
/// where the failure is discovered.
///
/// Both discovery paths call it — the ordinary turn's review phase below, and the
/// single-request readers whose refusal aborts a goal's fold. Best effort, like every other
/// audit write: a discovery that failed must not also fail the turn because the store refused
/// the note.
fn audit_discovery_failures(store: &Store, turn_id: &str, failures: &[DiscoveryFailure]) {
    for failure in failures {
        let mut detail = serde_json::json!({
            "turnId": turn_id,
            "operationId": failure.operation,
            "defect": failure.defect.as_str(),
            "detail": failure.message(),
        });
        if let Some(goal_id) = &failure.goal_id {
            detail["goalId"] = Value::String(goal_id.clone());
        }
        let _ = store.audit(REVIEW_DISCOVERY_AUDIT_KIND, detail);
    }
}

/// Puts one unreadable review request on the goal's own card, when the goal can be named.
///
/// The card's `next_action` is written through the same `GoalService::save` every other goal
/// transition uses. A terminal goal's card is its outcome, and a goal whose sentence names
/// something more specific (a red verdict, a budget stop) keeps that sentence — the durable
/// record of this failure is the audit row, which is always written.
fn note_discovery_on_goal(harness: &Harness, failure: &DiscoveryFailure) {
    let Some(goal_id) = &failure.goal_id else {
        return;
    };
    let service = harness.goal_service();
    let Ok(Some((revision, mut goal))) = service.read(goal_id) else {
        return;
    };
    if goal.status != GoalStatus::Active
        || (goal.next_action != "continue"
            && !goal.next_action.starts_with(REVIEW_UNREADABLE_NEXT_ACTION))
    {
        return;
    }
    goal.next_action = REVIEW_UNREADABLE_NEXT_ACTION.into();
    let _ = service.save(
        goal,
        Some(revision),
        &format!("goal-review-unreadable:{goal_id}:{}", failure.operation),
    );
}

async fn run_reviews(
    harness: &Harness,
    identity: &Identity,
    report: &TurnReport,
    cancel: CancelToken,
) -> Result<(), String> {
    let store = harness.store();
    // A result whose request cannot be read is one operation's defect. It is recorded durably
    // and reported at the end, and the goals whose requests were readable are still reviewed.
    let (asked, discovery_failures) = requests_collecting(store, identity, report)?;
    audit_discovery_failures(store, &report.turn_id, &discovery_failures);
    let mut first_error: Option<String> = None;
    for failure in &discovery_failures {
        note_discovery_on_goal(harness, failure);
        // The review phase returns one error; the others are logged so that a second unreadable
        // result is not silently dropped.
        match first_error {
            Some(_) => eprintln!("goal review {}: {}", report.turn_id, failure.message()),
            None => first_error = Some(failure.message()),
        }
    }
    for (id, criterion_revision) in asked {
        // A goal another turn already owns (a running continuation) is that turn's to review.
        // Skipping it is the intent; aborting here would also drop the other goals this turn
        // asked for.
        let Ok(_claim) = harness.inner.goal_claims.take(&id) else {
            continue;
        };
        if let Err(error) = review_one(
            harness,
            identity,
            report,
            &id,
            criterion_revision,
            cancel.clone(),
        )
        .await
        {
            // One goal's failure is not the turn's: the others still get their review. The
            // failed review settles the binding it was captured with before returning (see
            // `review_one`), so its request is not silently lost.
            first_error.get_or_insert(error);
        }
    }
    match first_error {
        Some(error) => Err(error),
        None => Ok(()),
    }
}

async fn review_one(
    harness: &Harness,
    identity: &Identity,
    report: &TurnReport,
    id: &str,
    criterion_revision: u64,
    cancel: CancelToken,
) -> Result<(), String> {
    let store = harness.store();
    let service = harness.goal_service();
    let (_, goal) = service.read(id)?.ok_or("unknown goal")?;
    if goal.status != GoalStatus::Active
        || goal.revision != criterion_revision
        || goal.has_unsettled_attempts()
    {
        return Ok(());
    }
    let workspace = &harness.config().workspace;
    let state = service.workspace_state(workspace)?;
    let digest = state.digest;
    let content_digest = state.content_digest;
    let observation = TurnObservation {
        turn_id: report.turn_id.clone(),
        attempt: goal.consumed_turns.len() as u64 + 1,
        workspace_digest: digest.clone(),
        content_digest,
        action_digest: pet_kernel::canonical::sha256_digest(report.answer.as_bytes()),
        artifact_digest: digest.clone(),
        new_facts_digest: goal_facts_digest(store, identity, &report.answer, &digest),
        work_requests: 0,
        active_ms: 0,
        waiting_user: nobody_answered(store, identity, &report.turn_id) > 0,
        blocked: false,
        model_done: false,
        evidence: vec![],
    };
    // The closure a failed review owes is captured before the review starts: once it runs, the
    // goal and the tree may move on, and settling whatever revision is current then would answer
    // a question nobody asked.
    let closure = ReviewClosure::new(
        super::evaluator::request_for(store, &goal, &report.turn_id, workspace),
        criterion_revision,
        &digest,
    )?;
    let review = match independent_with(
        harness,
        identity,
        &digest,
        ReviewAsk {
            goal: &goal,
            criterion_revision,
            parent_turn_id: &report.turn_id,
            count_turn: false,
            judge: goal.acceptance.judge,
            cancel,
            stopped: ReviewStop::Cancel,
        },
        Some(&closure),
    )
    .await
    {
        Ok(review) => review,
        Err(error) => return Err(failed_review_error(store, &closure, error)),
    };
    // `None` means "run the declared checks here", through the same `check::run` the goal
    // runner and a continuation use. An empty map would have judged every check as "not
    // reached", which is how a DONE on a mixed acceptance could never complete.
    service
        .judge_observation(
            id,
            observation,
            workspace,
            identity,
            Some(&digest),
            None,
            Some(review),
        )
        .await
        .map_err(|error| failed_review_error(store, &closure, error))?;
    Ok(())
}

/// Leaves the durable `unknown` a review that failed after it started owes.
///
/// The binding it settles is the one that review would have written: the pending row its
/// reviewer already owns, recognized by the captured tuple, or the tuple itself when no reviewer
/// got far enough to write a row. A row that already settled (or was retired) is left alone —
/// that answer is on record, and a second write would be a second claim about the same question.
/// Every refusal is returned: a failure that loses its own closure is how a goal waits forever.
fn settle_failed_review(store: &Store, closure: &ReviewClosure, error: &str) -> Result<(), String> {
    let rows = store
        .task_evaluator_bindings(&closure.binding.parent_turn_id)
        .map_err(|error| error.to_string())?;
    let captured = &closure.binding;
    let binding = match rows.into_iter().find(|row| {
        row.goal_id == captured.goal_id
            && row.goal_revision == captured.goal_revision
            && row.criterion_revision == captured.criterion_revision
            && row.workspace_digest == captured.workspace_digest
            && row.artifact_refs == captured.artifact_refs
    }) {
        // The reviewer really spawned: its row carries the task id a late answer would name,
        // and only that id can settle it. A derived id would collide with the unique index.
        Some(row) if row.state == "pending" => EvaluatorBinding {
            task_id: row.task_id,
            ..captured.clone()
        },
        // Settled or retired: this question already has an answer.
        Some(_) => return Ok(()),
        None => captured.clone(),
    };
    let reason = format!("the review for this turn failed before it could judge: {error}");
    let evidence = record_evaluator_evidence(
        store,
        &EvaluatorRecordFacts::of(&closure.request),
        &EvaluatorVerdict::Unknown,
        Some(&reason),
    )?;
    let digest = evidence.digest().to_string();
    let settled = match store.task_settle_unknown_evaluator(binding, digest) {
        Ok(EvaluatorSettleOutcome::Written | EvaluatorSettleOutcome::Duplicate) => Ok(()),
        Ok(EvaluatorSettleOutcome::Mismatch) => {
            Err("the failed review's binding no longer matches the row on record".into())
        }
        Err(error) => Err(error.to_string()),
    };
    evidence.adopt();
    settled
}

/// The error a failed review hands its caller, naming a settlement that itself failed.
fn failed_review_error(store: &Store, closure: &ReviewClosure, error: String) -> String {
    match settle_failed_review(store, closure, &error) {
        Ok(()) => error,
        Err(settle_error) => {
            format!("{error}; the failed review could not be settled: {settle_error}")
        }
    }
}

#[cfg(test)]
mod tests {
    use super::recorded_verdict;
    use crate::{Harness, HarnessConfig};

    fn harness(label: &str) -> Harness {
        let root = std::env::temp_dir().join(format!(
            "goal-review-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        Harness::open(HarnessConfig::new(&root, root.join("workspace"))).expect("the harness opens")
    }

    /// One reviewer endpoint: a loopback socket that answers exactly one request.
    ///
    /// The request is read in full — the headers and the body their `Content-Length` announces —
    /// before the answer is written, and the socket is closed in the order a client can rely on:
    /// answer flushed, write side shut, then read to EOF. Answering as soon as the header block
    /// has arrived and then dropping the connection leaves the request body unread, and the
    /// client meets that close while still writing: the attempt fails as "error sending request
    /// at the header stage" and the answer that was already queued is never read. That close is
    /// why a review of a goal this turn owns read as a reviewer that produced no verdict.
    ///
    /// Every wait is bounded: a connection that never arrives, a request that never completes and
    /// a peer that never closes all end the fixture instead of parking its thread — and the
    /// test's join on it — for the rest of the run.
    struct ReviewEndpoint {
        url: String,
        served: std::sync::Arc<std::sync::Mutex<ServedRequest>>,
        thread: Option<std::thread::JoinHandle<String>>,
    }

    /// What the endpoint's socket read, so a request that never completed is named as the
    /// fixture's own defect instead of being read as a reviewer's verdict.
    #[derive(Clone, Debug, Default)]
    struct ServedRequest {
        error: Option<String>,
        body_bytes: usize,
        announced: Option<usize>,
    }

    impl ServedRequest {
        fn complete(&self) -> bool {
            self.error.is_none()
                && self
                    .announced
                    .is_some_and(|length| self.body_bytes >= length)
        }
    }

    impl std::fmt::Display for ServedRequest {
        fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            match (&self.error, self.announced) {
                (Some(error), _) => {
                    write!(formatter, "the reviewer request did not complete: {error}")
                }
                (None, None) => write!(formatter, "no reviewer request had arrived"),
                (None, Some(announced)) => write!(
                    formatter,
                    "the reviewer request was read in full: {} of {announced} body bytes",
                    self.body_bytes
                ),
            }
        }
    }

    impl ReviewEndpoint {
        fn start(answer: &serde_json::Value) -> ReviewEndpoint {
            const ACCEPT: std::time::Duration = std::time::Duration::from_secs(30);
            const READ: std::time::Duration = std::time::Duration::from_secs(30);
            const DRAIN: std::time::Duration = std::time::Duration::from_secs(5);

            let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("reviewer endpoint");
            // Polled rather than blocking: the accept is then the deadline's to end.
            listener
                .set_nonblocking(true)
                .expect("the endpoint's accept is polled with a deadline");
            let url = format!(
                "http://{}/v1",
                listener.local_addr().expect("the endpoint's address")
            );
            let served = std::sync::Arc::new(std::sync::Mutex::new(ServedRequest::default()));
            let record = std::sync::Arc::clone(&served);
            let answer = answer.clone();
            let thread = std::thread::spawn(move || {
                use std::io::{Read, Write};
                let mut state = ServedRequest::default();
                let deadline = std::time::Instant::now() + ACCEPT;
                let accepted = loop {
                    match listener.accept() {
                        Ok(pair) => break Some(pair),
                        Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                            if std::time::Instant::now() >= deadline {
                                state.error = Some(format!("no connection within {ACCEPT:?}"));
                                break None;
                            }
                            std::thread::sleep(std::time::Duration::from_millis(5));
                        }
                        Err(error) => panic!("the reviewer endpoint could not accept: {error}"),
                    }
                };
                let Some((mut stream, _)) = accepted else {
                    *record.lock().expect("the endpoint's own record") = state;
                    return String::new();
                };
                // Winsock hands back a socket with the listener's non-blocking state, so the
                // accepted stream states its own mode: the read timeout below only has a
                // meaning on a blocking socket.
                stream
                    .set_nonblocking(false)
                    .expect("the reviewer socket blocks until its deadline");
                stream
                    .set_read_timeout(Some(READ))
                    .expect("the reviewer socket has a read deadline");
                let request = read_reviewer_request(
                    &mut stream,
                    &mut state,
                    std::time::Instant::now() + READ,
                );
                // Published before anything is answered: a caller that reads this record is
                // asking what the socket got, not what the client was told.
                *record.lock().expect("the endpoint's own record") = state;
                let Some(request) = request else {
                    return String::new();
                };
                let body = answer.to_string();
                let stream_body = format!(
                    "data: {}\n\ndata: {}\n\ndata: [DONE]\n\n",
                    serde_json::json!({"choices":[{"index":0,"delta":{"content":body}}]}),
                    serde_json::json!({"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}),
                );
                write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n{stream_body}"
                )
                .expect("write the reviewer answer");
                stream.flush().expect("the reviewer answer is on the wire");
                // The client reads the answer and closes: shutting the write side first makes
                // that close orderly instead of a reset that can discard the bytes the client
                // has not read yet.
                stream
                    .shutdown(std::net::Shutdown::Write)
                    .expect("the reviewer answer is closed");
                stream
                    .set_read_timeout(Some(DRAIN))
                    .expect("the drain has a deadline");
                let mut sink = [0u8; 1024];
                while matches!(stream.read(&mut sink), Ok(count) if count > 0) {}
                String::from_utf8_lossy(&request).into_owned()
            });
            ReviewEndpoint {
                url,
                served,
                thread: Some(thread),
            }
        }

        fn url(&self) -> &str {
            &self.url
        }

        /// What the socket read. Read before the verdict is asserted: a fixture that could not
        /// read its request is a broken premise of the test, not the review's answer.
        fn served(&self) -> ServedRequest {
            self.served
                .lock()
                .expect("the endpoint's own record")
                .clone()
        }

        /// The bytes the reviewer sent, once the endpoint has answered them.
        fn request(mut self) -> String {
            self.thread
                .take()
                .expect("the endpoint owns its thread")
                .join()
                .expect("the reviewer endpoint answered one request")
        }
    }

    /// Reads one whole reviewer request: its headers, then the body they announce.
    ///
    /// Bounded by `deadline`: a socket read that times out before it is retried while the clock
    /// allows, so the bound is the deadline's and not the OS's own timeout spelling. A request
    /// that never completes is recorded as this fixture's failure and answered with nothing, so
    /// the caller reports it by name.
    fn read_reviewer_request(
        stream: &mut std::net::TcpStream,
        state: &mut ServedRequest,
        deadline: std::time::Instant,
    ) -> Option<Vec<u8>> {
        use std::io::Read;
        let mut request = Vec::new();
        let mut chunk = [0u8; 4096];
        let mut headers_end = None;
        while headers_end.is_none() {
            match stream.read(&mut chunk) {
                Ok(0) => {
                    state.error = Some("the connection closed inside the header block".into());
                    return None;
                }
                Ok(count) => {
                    request.extend_from_slice(&chunk[..count]);
                    headers_end = request
                        .windows(4)
                        .position(|window| window == b"\r\n\r\n")
                        .map(|position| position + 4);
                }
                Err(error)
                    if matches!(
                        error.kind(),
                        std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                    ) =>
                {
                    if std::time::Instant::now() >= deadline {
                        state.error = Some("the header block did not complete in time".into());
                        return None;
                    }
                }
                Err(error) => {
                    state.error = Some(format!("read the reviewer request: {error}"));
                    return None;
                }
            }
        }
        let head = headers_end.expect("the loop only ends with a header block");
        let Some(announced) = String::from_utf8_lossy(&request[..head])
            .lines()
            .find_map(|line| {
                line.to_ascii_lowercase()
                    .strip_prefix("content-length:")
                    .and_then(|value| value.trim().parse::<usize>().ok())
            })
        else {
            state.error = Some("the request announced no Content-Length".into());
            return None;
        };
        state.announced = Some(announced);
        state.body_bytes = request.len().saturating_sub(head);
        while request.len() < head + announced {
            match stream.read(&mut chunk) {
                Ok(0) => {
                    state.error = Some(format!(
                        "the connection closed after {} of {announced} body bytes",
                        state.body_bytes
                    ));
                    return None;
                }
                Ok(count) => {
                    request.extend_from_slice(&chunk[..count]);
                    state.body_bytes = request.len().saturating_sub(head);
                }
                Err(error)
                    if matches!(
                        error.kind(),
                        std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                    ) =>
                {
                    if std::time::Instant::now() >= deadline {
                        state.error = Some(format!(
                            "the body did not complete in time: {} of {announced} bytes",
                            state.body_bytes
                        ));
                        return None;
                    }
                }
                Err(error) => {
                    state.error = Some(format!("read the reviewer request body: {error}"));
                    return None;
                }
            }
        }
        Some(request)
    }

    /// The closure a review carries: the request its goal asked for and the binding tuple.
    fn closure_for(turn: &str, goal: &str, revision: u64) -> super::ReviewClosure {
        let request = crate::goals::evaluator::EvaluatorRequest {
            goal_id: goal.into(),
            goal_revision: revision,
            goal_objective: "deliver the report".into(),
            goal_source: Default::default(),
            parent_turn_id: turn.into(),
            subject_digest: format!("sha256:subject-{}", revision),
            criteria: Vec::new(),
            rubrics: Vec::new(),
            artifacts: Vec::new(),
            evidence: Vec::new(),
            material_truncated: false,
        };
        super::ReviewClosure::new(request, revision, "sha256:tree-failed")
            .expect("the tuple is named")
    }

    /// Everything durable that explains a verdict, so a failure reads the records instead of
    /// needing a second run: each binding with the bytes its evidence reference names, the
    /// children's own results, the goals' cards, and the review audit rows.
    fn review_diagnostics(
        store: &pet_store::Store,
        service: &crate::goals::GoalService,
        turn_id: &str,
        goals: &[&str],
    ) -> String {
        let mut lines = Vec::new();
        match store.task_evaluator_bindings(turn_id) {
            Ok(rows) if rows.is_empty() => lines.push("binding: none".into()),
            Ok(rows) => {
                for row in rows {
                    let evidence = row
                        .evidence_ref
                        .as_deref()
                        .and_then(|reference| store.get_blob(reference).ok())
                        .map(|bytes| String::from_utf8_lossy(&bytes).into_owned())
                        .unwrap_or_else(|| "<no evidence blob>".into());
                    lines.push(format!(
                        "binding task={} goal={} rev={} crit={} tree={} snake={:?} state={} verdict={:?} evidence={}",
                        row.task_id,
                        row.goal_id,
                        row.goal_revision,
                        row.criterion_revision,
                        row.workspace_digest,
                        row.artifact_refs,
                        row.state,
                        row.verdict,
                        evidence.trim()
                    ));
                }
            }
            Err(error) => lines.push(format!("bindings unreadable: {error}")),
        }
        match store.task_results(turn_id) {
            Ok(results) if results.is_empty() => lines.push("child result: none".into()),
            Ok(results) => {
                for result in results {
                    let summary: String = result.summary.chars().take(600).collect();
                    lines.push(format!(
                        "child result task={} kind={} verification={} resultRef={} summary={summary}",
                        result.task_id, result.kind, result.verification_state, result.result_ref
                    ));
                }
            }
            Err(error) => lines.push(format!("child results unreadable: {error}")),
        }
        for goal_id in goals {
            match service.read(goal_id) {
                Ok(Some((revision, goal))) => lines.push(format!(
                    "goal {goal_id} rev={revision} status={:?} next={}",
                    goal.status, goal.next_action
                )),
                Ok(None) => lines.push(format!("goal {goal_id}: absent")),
                Err(error) => lines.push(format!("goal {goal_id} unreadable: {error}")),
            }
        }
        match store.audit_log(128) {
            Ok(rows) => {
                for row in rows
                    .into_iter()
                    .filter(|row| row.kind.starts_with("turn_review") || row.kind == "task_budget")
                {
                    lines.push(format!("audit {} {}", row.kind, row.detail));
                }
            }
            Err(error) => lines.push(format!("audit unreadable: {error}")),
        }
        lines.join("\n  ")
    }

    /// A review that failed after its reviewer spawned settles the child's own binding.
    ///
    /// Red before the fix: the failure settlement re-derived a task id and swallowed the
    /// unique-index conflict, so the real pending row was never settled.
    #[tokio::test]
    async fn a_failed_review_settles_the_pending_row_its_reviewer_owns() {
        use pet_store::tasks::EvaluatorBinding;

        let harness = harness("failed-review-real");
        let store = harness.store().clone();
        let closure = closure_for("turn:failed", "goal:failed", 1);
        let real = EvaluatorBinding {
            task_id: "evaluator:real-child".into(),
            ..closure.binding.clone()
        };
        store
            .task_record_evaluator_binding(real.clone())
            .expect("the reviewer's binding is pending");

        super::settle_failed_review(&store, &closure, "the review could not be read back")
            .expect("the failed review is settled");

        let rows = store
            .task_evaluator_bindings(&real.parent_turn_id)
            .expect("bindings");
        assert_eq!(
            rows.len(),
            1,
            "the derived id is not inserted beside the real row: {rows:?}"
        );
        assert_eq!(
            rows[0].task_id, real.task_id,
            "the child's own id is the one settled"
        );
        assert_eq!(rows[0].state, "settled");
        assert_eq!(rows[0].verdict.as_deref(), Some("unknown"));
        assert!(
            rows[0]
                .evidence_ref
                .as_deref()
                .is_some_and(|reference| !reference.is_empty()),
            "the settlement names its record"
        );
        assert_ne!(closure.binding.task_id, real.task_id);
    }

    /// A review that failed at revision 1 settles revision 1 after the goal moved to 2.
    ///
    /// Red before the fix: the settlement re-read the goal and derived its binding from the
    /// revision it found, leaving the real row pending and claiming a question nobody asked.
    #[tokio::test]
    async fn a_failed_review_settles_the_revision_it_captured_not_the_goal_it_finds() {
        use crate::goals::{AcceptanceSpec, GoalBudget, GoalRecord, GoalService};
        use pet_store::tasks::EvaluatorBinding;
        use serde_json::json;

        let harness = harness("failed-review-bump");
        let store = harness.store().clone();
        let service = GoalService::new(store.clone());
        let rubric = store
            .put_blob(b"The report must state what was delivered and why.")
            .expect("the rubric is durable");
        let acceptance: AcceptanceSpec = serde_json::from_value(json!({
            "mode": "all",
            "judge": "evaluator",
            "criteria": [{
                "id": "quality",
                "statement": "the report answers the request",
                "required": true,
                "kind": "rubric",
                "evidence": {
                    "rubricRef": format!("blob:{}", rubric.digest),
                    "judgeRef": "judge:test",
                    "rubricSha": rubric.digest,
                },
                "independence": "machine",
            }],
        }))
        .expect("acceptance");
        let mut goal = GoalRecord::create(
            "goal:failed",
            "deliver the report",
            "workspace:failed",
            "config:failed",
            acceptance,
            GoalBudget::default(),
            true,
        )
        .expect("goal");
        service
            .save(goal.clone(), None, "create:failed")
            .expect("saved");

        let request = crate::goals::evaluator::request_for(
            &store,
            &goal,
            "turn:failed",
            &harness.config().workspace,
        );
        let closure = super::ReviewClosure::new(request, goal.revision, "sha256:tree-failed")
            .expect("the tuple is named");
        let real = EvaluatorBinding {
            task_id: "evaluator:real-child".into(),
            ..closure.binding.clone()
        };
        store
            .task_record_evaluator_binding(real.clone())
            .expect("the reviewer's binding is pending");

        goal.revision = 2;
        service
            .save(goal, Some(1), "bump:failed")
            .expect("revision 2 saved");

        super::settle_failed_review(&store, &closure, "the review could not run")
            .expect("the failed review is settled");

        let rows = store
            .task_evaluator_bindings(&real.parent_turn_id)
            .expect("bindings");
        assert_eq!(
            rows.len(),
            1,
            "only the captured revision is settled: {rows:?}"
        );
        assert_eq!(rows[0].goal_revision, 1);
        assert_eq!(rows[0].task_id, real.task_id);
        assert_eq!(rows[0].state, "settled");
        assert!(
            rows.iter().all(|row| row.goal_revision != 2),
            "the revision the goal moved to is not this review's to settle: {rows:?}"
        );
    }

    /// The material a review captured is the material its reviewer and its binding got.
    ///
    /// The tree changes between the capture and the reviewer call. If the review read the
    /// request a second time, the reviewer would judge the new bytes and the spawned binding
    /// would name them, while the durable closure still named the old ones — the exact window
    /// the failed-review settlement had to close.
    #[tokio::test(flavor = "multi_thread")]
    async fn the_reviewer_and_its_binding_use_the_material_the_capture_read() {
        use crate::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
        use crate::goals::acceptance::GoalJudge;
        use crate::goals::evaluator::EvaluatorVerdict;
        use crate::goals::{AcceptanceSpec, GoalBudget, GoalRecord, GoalService};
        use serde_json::json;

        // The reviewer role answers exactly one request: the bytes it was shown are returned,
        // so the captured material can be read back out of the reviewer's own request.
        let endpoint = ReviewEndpoint::start(
            &json!({"verdict": "DONE", "evidence": "the material was read in full"}),
        );

        let root = std::env::temp_dir().join(format!(
            "goal-review-capture-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::write(workspace.join("report.md"), b"report version one").expect("the report");
        let mut config = HarnessConfig::new(root.join("store"), &workspace);
        config.workspace_id = "workspace:capture".into();
        config.workflow = crate::ApprovalPolicy::Allow;
        config.loop_config.mode = pet_kernel::ports::PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        let harness = Harness::open(config).expect("harness");

        let connection = "conn:capture-review";
        std::env::set_var(
            crate::provider_factory::credential_env_name(connection),
            "reviewer-test-key",
        );
        let config_service = ConfigService::new(harness.store().clone());
        let document = json!({
            "connections": [{
                "connectionId": connection,
                "label": "reviewer",
                "protocol": "openai_chat",
                "baseUrl": endpoint.url(),
                "credentialRef": "reviewer-test",
                "models": [{"id":"reviewer-model", "facts": {
                    "contextWindow":{"value":32768,"source":"user"},
                    "maxOutputTokens":{"value":4096,"source":"user"},
                    "toolCalling":{"state":"supported","source":"user"}
                }}]
            }],
            "assistantModelRef":{"connectionId":connection,"modelId":"reviewer-model"},
            "sessionModelRefs":{},
            "fishSchool":{"enabled":true,"roles":[{
                "roleId":"reviewer","name":"Reviewer","kind":"reviewer",
                "modelRef":{"connectionId":connection,"modelId":"reviewer-model"},
                "enabled":true,"instructions":"review independently"
            }]}
        });
        let current = config_service
            .get(ConfigService::CONNECTIONS)
            .expect("read config");
        let reply = config_service
            .patch(
                PatchRequest {
                    namespace: ConfigService::CONNECTIONS.into(),
                    expected_revision: current.map(|row| row.revision),
                    patch: document,
                    mutation_id: "mutation:capture-review".into(),
                },
                &LiveState::idle(),
            )
            .expect("save reviewer config");
        assert!(matches!(reply, PatchReply::Committed(_)));

        let acceptance: AcceptanceSpec = serde_json::from_value(json!({
            "mode": "all",
            "judge": "evaluator",
            "criteria": [{
                "id": "file",
                "statement": "the report is on disk",
                "required": true,
                "kind": "artifact",
                "evidence": {"path": "report.md", "expect": {"exists": true, "sizeMin": 1}},
                "independence": "machine",
            }],
        }))
        .expect("acceptance");
        let goal = GoalRecord::create(
            "goal:capture",
            "deliver the report",
            "workspace:capture",
            "config:capture",
            acceptance,
            GoalBudget::default(),
            true,
        )
        .expect("goal");
        let service = GoalService::new(harness.store().clone());
        service
            .save(goal.clone(), None, "create:capture")
            .expect("saved");

        let workspace_digest = service
            .workspace_state(&workspace)
            .expect("the tree")
            .digest;
        let request = crate::goals::evaluator::request_for(
            harness.store(),
            &goal,
            "turn:capture",
            &workspace,
        );
        let captured_digest = pet_kernel::canonical::sha256_digest(b"report version one");
        assert_eq!(request.artifacts.len(), 1, "one artifact criterion");
        assert_eq!(
            request.artifacts[0].digest.as_deref(),
            Some(captured_digest.as_str()),
            "the capture read the bytes on disk at that moment"
        );
        let closure = super::ReviewClosure::new(request, goal.revision, &workspace_digest)
            .expect("the tuple is named");

        // The tree moves on after the capture, before the reviewer runs.
        std::fs::write(workspace.join("report.md"), b"report version two")
            .expect("the report changed");
        harness
            .tasks()
            .begin_turn("turn:capture", &workspace, None)
            .expect("the turn's budget pool");
        let identity = harness.instance_identity().with_turn("turn:capture");
        let review = super::independent_with(
            &harness,
            &identity,
            &workspace_digest,
            super::ReviewAsk {
                goal: &goal,
                criterion_revision: goal.revision,
                parent_turn_id: "turn:capture",
                count_turn: false,
                judge: GoalJudge::Evaluator,
                cancel: pet_kernel::CancelToken::new(),
                stopped: super::ReviewStop::Cancel,
            },
            Some(&closure),
        )
        .await
        .expect("the review runs");

        let seen = endpoint.request();
        assert!(
            seen.contains("report version one"),
            "the reviewer is shown the captured bytes"
        );
        assert!(
            !seen.contains("report version two"),
            "the reviewer is not shown the tree as it moved later"
        );

        let rows = harness
            .store()
            .task_evaluator_bindings("turn:capture")
            .expect("bindings");
        assert_eq!(rows.len(), 1, "{rows:?}");
        assert_eq!(
            rows[0].artifact_refs, closure.binding.artifact_refs,
            "the spawned binding names the captured material"
        );
        assert_eq!(rows[0].workspace_digest, workspace_digest);
        assert_eq!(rows[0].goal_revision, goal.revision);
        assert_eq!(rows[0].criterion_revision, goal.revision);
        assert_eq!(rows[0].state, "settled");
        assert!(
            !rows[0]
                .artifact_refs
                .contains(&pet_kernel::canonical::sha256_digest(b"report version two")),
            "the later bytes are not this review's material: {rows:?}"
        );
        assert_eq!(review.verdict, EvaluatorVerdict::Unknown);
        let reason = review.reason.unwrap_or_default();
        assert!(
            reason.contains("changed while the evaluation ran"),
            "the moved tree is still reported: {reason}"
        );
    }

    /// Only a settled binding with **every** field equal to this review may be read back.
    ///
    /// Read back by (turn, goal, revision) alone, a DONE about different material would become
    /// this review's verdict — the cross-subject reuse a conflict used to allow.
    #[tokio::test]
    async fn only_an_exact_settled_binding_is_read_back() {
        use pet_store::tasks::{EvaluatorBinding, EvaluatorSettlement};

        let harness = harness("binding-match");
        let store = harness.store().clone();
        let exact = EvaluatorBinding {
            task_id: "evaluator:exact".into(),
            parent_turn_id: "turn:match".into(),
            goal_id: "goal:match".into(),
            goal_revision: 1,
            criterion_revision: 1,
            workspace_digest: "sha256:tree-1".into(),
            artifact_refs: vec!["sha256:a".into()],
        };
        store
            .task_record_evaluator_binding(exact.clone())
            .expect("binding recorded");
        store
            .task_settle_evaluator(EvaluatorSettlement {
                task_id: exact.task_id.clone(),
                parent_turn_id: exact.parent_turn_id.clone(),
                goal_id: exact.goal_id.clone(),
                goal_revision: exact.goal_revision,
                criterion_revision: exact.criterion_revision,
                workspace_digest: exact.workspace_digest.clone(),
                artifact_refs: exact.artifact_refs.clone(),
                verdict: "done".into(),
                evidence_ref: "blob:done".into(),
            })
            .expect("settled");

        assert_eq!(
            recorded_verdict(&store, &exact)
                .expect("lookup")
                .map(|(verdict, _)| verdict),
            Some(super::EvaluatorVerdict::Pass),
            "the exact tuple reads its own verdict"
        );

        let mut other_material = exact.clone();
        other_material.workspace_digest = "sha256:tree-2".into();
        other_material.artifact_refs = vec!["sha256:b".into()];
        assert!(
            recorded_verdict(&store, &other_material)
                .expect("lookup")
                .is_none(),
            "a verdict about another tree is not this review's verdict"
        );

        // A pending row has not answered anything: it is not a verdict to read back.
        let pending = EvaluatorBinding {
            task_id: "evaluator:pending".into(),
            goal_revision: 2,
            ..exact.clone()
        };
        store
            .task_record_evaluator_binding(pending.clone())
            .expect("pending recorded");
        assert!(recorded_verdict(&store, &pending)
            .expect("lookup")
            .is_none());
    }

    /// A goal another turn already owns is skipped; it must not abort the other reviews this
    /// turn asked for.
    ///
    /// Two goals are submitted in the same ordinary turn and the first one's claim is held by
    /// a running turn. Red before the fix: `goal_claims.take(..)?` returned from the whole
    /// loop, so the second goal's review was never started and nothing was recorded for it.
    ///
    /// The reviewer fixture reads the request in full before it answers. One that closes with
    /// the request body still unread fails the client's own send, and the review then lands as
    /// `unknown` for a reason that has nothing to do with the claim — the shape this test used
    /// to read as "the second goal's review never ran".
    #[tokio::test(flavor = "multi_thread")]
    async fn a_claimed_goal_does_not_abort_the_other_reviews_of_the_turn() {
        use crate::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
        use crate::goals::{AcceptanceSpec, GoalBudget, GoalRecord, GoalService};
        use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
        use serde_json::json;
        use std::sync::Arc;

        // The reviewer role answers exactly one request, for goal:b.
        let endpoint = ReviewEndpoint::start(
            &json!({"verdict": "DONE", "evidence": "the material was read in full"}),
        );

        let root = std::env::temp_dir().join(format!(
            "goal-review-claims-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let mut config = HarnessConfig::new(root.join("store"), &workspace);
        config.workspace_id = "workspace:claims".into();
        config.workflow = crate::ApprovalPolicy::Allow;
        config.loop_config.mode = pet_kernel::ports::PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": "goal:a", "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": "goal:b", "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("Both are ready."),
        ])));
        let harness = Harness::open(config)
            .expect("harness")
            .with_provider(provider);

        // The reviewer role, exactly as a deployment configures it.
        let connection = "conn:claims-review";
        std::env::set_var(
            crate::provider_factory::credential_env_name(connection),
            "reviewer-test-key",
        );
        let config_service = ConfigService::new(harness.store().clone());
        let document = json!({
            "connections": [{
                "connectionId": connection,
                "label": "reviewer",
                "protocol": "openai_chat",
                "baseUrl": endpoint.url(),
                "credentialRef": "reviewer-test",
                "models": [{"id":"reviewer-model", "facts": {
                    "contextWindow":{"value":32768,"source":"user"},
                    "maxOutputTokens":{"value":4096,"source":"user"},
                    "toolCalling":{"state":"supported","source":"user"}
                }}]
            }],
            "assistantModelRef":{"connectionId":connection,"modelId":"reviewer-model"},
            "sessionModelRefs":{},
            "fishSchool":{"enabled":true,"roles":[{
                "roleId":"reviewer","name":"Reviewer","kind":"reviewer",
                "modelRef":{"connectionId":connection,"modelId":"reviewer-model"},
                "enabled":true,"instructions":"review independently"
            }]}
        });
        let current = config_service
            .get(ConfigService::CONNECTIONS)
            .expect("read config");
        let reply = config_service
            .patch(
                PatchRequest {
                    namespace: ConfigService::CONNECTIONS.into(),
                    expected_revision: current.map(|row| row.revision),
                    patch: document,
                    mutation_id: "mutation:claims-review".into(),
                },
                &LiveState::idle(),
            )
            .expect("save reviewer config");
        assert!(matches!(reply, PatchReply::Committed(_)));

        let rubric = harness
            .store()
            .put_blob(b"The report must state what was delivered and why.")
            .expect("the rubric is durable");
        let service = GoalService::new(harness.store().clone());
        for id in ["goal:a", "goal:b"] {
            let acceptance: AcceptanceSpec = serde_json::from_value(json!({
                "mode": "all",
                "judge": "evaluator",
                "criteria": [{
                    "id": "quality",
                    "statement": "the report answers the request",
                    "required": true,
                    "kind": "rubric",
                    "evidence": {
                        "rubricRef": format!("blob:{}", rubric.digest),
                        "judgeRef": "judge:test",
                        "rubricSha": rubric.digest,
                    },
                    "independence": "machine",
                }],
            }))
            .expect("acceptance");
            let mut goal = GoalRecord::create(
                id,
                "deliver the report",
                "workspace:claims",
                "config:claims",
                acceptance,
                GoalBudget::default(),
                true,
            )
            .expect("goal");
            goal.created_by = Some(crate::goals::fold::GoalCreator::Model);
            service
                .save(goal, None, &format!("create:{id}"))
                .expect("saved");
        }

        // A running turn owns goal:a, exactly as `run_goal` does for its whole run.
        let held = harness
            .inner
            .goal_claims
            .take("goal:a")
            .expect("goal:a is claimed by another turn");

        let identity = harness.instance_identity().with_turn("turn:claims");
        harness
            .run_once(
                identity,
                "submission:claims",
                &json!({"text": "submit both goals"}),
                pet_loop::TurnControl {
                    cancel: pet_kernel::CancelToken::new(),
                    display: Arc::new(pet_loop::NullDisplay),
                    approvals: Arc::new(pet_loop::ScriptedBroker::new(
                        pet_loop::ApprovalDecision::Allow,
                    )),
                    steering: Arc::new(pet_loop::SharedSteering::new()),
                },
            )
            .await
            .expect("the ordinary turn runs");
        drop(held);

        let bindings = harness
            .store()
            .task_evaluator_bindings("turn:claims")
            .expect("bindings");
        let served = endpoint.served();
        let diagnostics = format!(
            "{}\n  reviewer endpoint: {served}",
            review_diagnostics(
                harness.store(),
                &service,
                "turn:claims",
                &["goal:a", "goal:b"],
            )
        );
        assert_eq!(
            bindings.len(),
            1,
            "only the goal this turn owns is reviewed: {bindings:?}\n  {diagnostics}"
        );
        assert_eq!(bindings[0].goal_id, "goal:b", "{diagnostics}");
        assert_eq!(bindings[0].state, "settled", "{diagnostics}");
        // Checked after the binding: a review that never ran sent no request, and that is the
        // binding assertions' fact to report first. A reviewer that did run must have had its
        // whole request read before the answer below means anything.
        assert!(
            served.complete(),
            "the reviewer endpoint did not read one whole request: {served}\n  {diagnostics}"
        );
        assert_eq!(
            bindings[0].verdict.as_deref(),
            Some("done"),
            "the second goal's review really ran\n  {diagnostics}"
        );
        let (_, goal_b) = service.read("goal:b").expect("read").expect("goal b");
        assert_eq!(
            goal_b.status,
            crate::goals::GoalStatus::Completed,
            "{}\n  {diagnostics}",
            goal_b.next_action
        );
        let (_, goal_a) = service.read("goal:a").expect("read").expect("goal a");
        assert_eq!(
            goal_a.status,
            crate::goals::GoalStatus::Active,
            "the claimed goal is untouched: {}\n  {diagnostics}",
            goal_a.next_action
        );
        // The reviewer answered exactly one request; it was the review of the goal this turn
        // owns.
        let asked = endpoint.request();
        assert!(
            asked.contains("goal:b"),
            "the reviewer was asked about the goal this turn owns"
        );
        assert!(
            !asked.contains("goal:a"),
            "the claimed goal was not handed to the reviewer"
        );
    }

    /// A `goal.update` result the discovery path cannot read is reported, and the turn's other
    /// review requests still reach their reviews.
    ///
    /// Red before the fix: the scan returned at the first unreadable result, so the request of
    /// the goal recorded after it was lost with it.
    #[tokio::test]
    async fn an_unreadable_review_request_does_not_drop_the_healthy_goal() {
        use pet_kernel::event::Category;
        use pet_store::NewEvent;
        use serde_json::json;

        let harness = harness("discovery");
        let store = harness.store().clone();
        let identity = harness.instance_identity().with_turn("turn:discovery");

        let arguments = store.put_blob(b"{}").expect("arguments durably stored");
        let before = store
            .put_blob(br#"{"reviewRequested":true,"goalId":"goal:before","criterionRevision":7}"#)
            .expect("the first healthy result is durable");
        let after = store
            .put_blob(br#"{"reviewRequested":true,"goalId":"goal:after","criterionRevision":9}"#)
            .expect("the second healthy result is durable");
        let broken = store
            .put_blob(b"review requested, but nobody wrote JSON")
            .expect("unparsable result durably stored");
        // A reference nothing was stored under: the record names output that cannot be read.
        let mut missing = serde_json::to_value(&broken).expect("blob ref");
        missing["digest"] = json!(format!("sha256:{}", "0".repeat(64)));

        let mut events = Vec::new();
        for (index, (operation, output)) in [
            (
                "operation:before",
                serde_json::to_value(&before).expect("blob ref"),
            ),
            (
                "operation:broken",
                serde_json::to_value(&broken).expect("blob ref"),
            ),
            ("operation:missing", missing),
            (
                "operation:after",
                serde_json::to_value(&after).expect("blob ref"),
            ),
        ]
        .into_iter()
        .enumerate()
        {
            events.push(NewEvent::new(
                format!("event:discovery-call{index}"),
                Category::ToolCall,
                &identity,
                json!({
                    "operationId": operation,
                    "toolName": "goal.update",
                    "toolImplementationVersion": "goal-update-v1",
                    "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
                    "argumentsRef": serde_json::to_value(&arguments).expect("blob ref"),
                    "effectClass": "read",
                    "target": {"targetKind": "file", "normalizedTarget": "goals/review.json"},
                }),
            ));
            events.push(NewEvent::new(
                format!("event:discovery-result{index}"),
                Category::ToolResult,
                &identity,
                json!({
                    "operationId": operation,
                    "outcome": "succeeded",
                    "pairState": "paired",
                    "outputRef": output,
                }),
            ));
        }
        let written = store.append_events(events).expect("the turn's records");
        let last = written
            .iter()
            .map(|event| event.sequence)
            .max()
            .expect("sequences");
        store
            .publish_through(&identity.session_id, &identity.branch_id, last)
            .expect("published");

        let (asked, failures) =
            super::reviews_asked_collecting(&store, &identity, "turn:discovery")
                .expect("discovery reports unreadable results instead of aborting");
        assert_eq!(
            asked.get("goal:before"),
            Some(&7),
            "the request recorded before the broken one survives: {asked:?}"
        );
        assert_eq!(
            asked.get("goal:after"),
            Some(&9),
            "the request recorded after the broken one survives: {asked:?}"
        );
        assert_eq!(asked.len(), 2, "{asked:?}");
        assert_eq!(
            failures.len(),
            2,
            "both broken records are reported: {failures:?}"
        );
        assert!(
            failures
                .iter()
                .any(|failure| failure.message().contains("operation:broken")),
            "{failures:?}"
        );
        assert!(
            failures
                .iter()
                .any(|failure| failure.message().contains("operation:missing")),
            "{failures:?}"
        );
    }

    /// A `succeeded` result that names no output is a failure of discovery, not a turn that
    /// asked for nothing.
    ///
    /// Red before the fix: the scan `continue`d past a result without `outputRef`, so the
    /// request it might have carried was silently dropped and the goal card never said why.
    #[tokio::test]
    async fn a_succeeded_result_without_output_is_a_reported_failure() {
        use pet_kernel::event::Category;
        use pet_store::NewEvent;
        use serde_json::json;

        let harness = harness("discovery-output-missing");
        let store = harness.store().clone();
        let identity = harness.instance_identity().with_turn("turn:discovery");
        // The call still says which goal its answer was about; the result names no output.
        let arguments = store
            .put_blob(br#"{"goalId":"goal:silent","status":"submit_review"}"#)
            .expect("arguments durably stored");
        let healthy = store
            .put_blob(br#"{"reviewRequested":true,"goalId":"goal:healthy","criterionRevision":3}"#)
            .expect("the healthy result is durable");

        let mut events = Vec::new();
        for (index, (operation, output)) in [
            ("operation:silent", None),
            (
                "operation:healthy",
                Some(serde_json::to_value(&healthy).expect("blob ref")),
            ),
        ]
        .into_iter()
        .enumerate()
        {
            events.push(NewEvent::new(
                format!("event:silent-call{index}"),
                Category::ToolCall,
                &identity,
                json!({
                    "operationId": operation,
                    "toolName": "goal.update",
                    "toolImplementationVersion": "goal-update-v1",
                    "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
                    "argumentsRef": serde_json::to_value(&arguments).expect("blob ref"),
                    "effectClass": "read",
                    "target": {"targetKind": "file", "normalizedTarget": "goals/review.json"},
                }),
            ));
            let mut result = json!({
                "operationId": operation,
                "outcome": "succeeded",
                "pairState": "paired",
            });
            if let Some(output) = output {
                result["outputRef"] = output;
            }
            events.push(NewEvent::new(
                format!("event:silent-result{index}"),
                Category::ToolResult,
                &identity,
                result,
            ));
        }
        let written = store.append_events(events).expect("the turn's records");
        let last = written
            .iter()
            .map(|event| event.sequence)
            .max()
            .expect("sequences");
        store
            .publish_through(&identity.session_id, &identity.branch_id, last)
            .expect("published");

        let (asked, failures) =
            super::reviews_asked_collecting(&store, &identity, "turn:discovery")
                .expect("discovery reports the silent result instead of skipping it");
        assert_eq!(
            asked.get("goal:healthy"),
            Some(&3),
            "the readable request is still discovered: {asked:?}"
        );
        assert_eq!(failures.len(), 1, "{failures:?}");
        let failure = &failures[0];
        assert!(
            failure.message().contains("no output reference"),
            "{failure:?}"
        );
        assert_eq!(
            failure.goal_id.as_deref(),
            Some("goal:silent"),
            "the call's arguments name the goal the silent answer was about"
        );
        assert!(matches!(failure.defect, super::DiscoveryDefect::Missing));

        // The single-request reader refuses the same record, and files the same durable row:
        // that reader is what a goal's own turn uses, where the refusal aborts the fold and the
        // card is never reached.
        let refusal = super::reviews_asked(&store, &identity, "turn:discovery")
            .expect_err("the single reader refuses the unreadable result");
        assert!(refusal.contains("no output reference"), "{refusal}");
        let rows: Vec<_> = store
            .audit_log(32)
            .expect("the audit log reads")
            .into_iter()
            .filter(|row| row.kind == "turn_review_unreadable")
            .collect();
        assert_eq!(rows.len(), 1, "one row per unreadable request: {rows:?}");
        assert_eq!(rows[0].detail["turnId"], "turn:discovery");
        assert_eq!(rows[0].detail["operationId"], "operation:silent");
        assert_eq!(rows[0].detail["goalId"], "goal:silent");
        assert_eq!(rows[0].detail["defect"], "outputMissing");
    }

    fn review_command_fixture(
        harness: &Harness,
        label: &str,
        bad_cwd: bool,
    ) -> (
        std::path::PathBuf,
        crate::goals::GoalRecord,
        std::path::PathBuf,
        String,
        pet_kernel::Identity,
    ) {
        let root = std::env::temp_dir().join(format!(
            "review-cmd-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        std::fs::create_dir_all(&root).expect("fixture root");
        std::fs::create_dir_all(&harness.config().workspace).expect("workspace dir");
        let slow_py = root.join("review_slow_check.py");
        let marker = root.join("review-check.marker");
        std::fs::write(
            &slow_py,
            "import os, sys, time\n\
             with open(sys.argv[1], 'w') as f:\n\
             \x20   f.write(str(os.getpid()))\n\
             time.sleep(60)\n",
        )
        .expect("script");
        let cwd = if bad_cwd { "missing-review-cwd" } else { "." };
        let command = if bad_cwd {
            serde_json::json!(["python", "-B", "-c", "exit 0"])
        } else {
            serde_json::json!([
                "python",
                "-B",
                pet_kernel::paths::display_path(&slow_py),
                pet_kernel::paths::display_path(&marker)
            ])
        };
        let acceptance: crate::goals::AcceptanceSpec = serde_json::from_value(serde_json::json!({
            "mode": "all",
            "criteria": [{
                "id": "check:review-cmd",
                "statement": "review command check",
                "required": true,
                "kind": "check",
                "evidence": {
                    "command": command,
                    "cwd": cwd,
                    "timeoutMs": 15000,
                    "maxOutputBytes": 4096,
                    "expectedExit": 0
                },
                "independence": "machine"
            }]
        }))
        .expect("acceptance");
        let service = harness.goal_service();
        let goal_id = format!("goal:review-{label}");
        let goal = crate::goals::GoalRecord::create(
            &goal_id,
            "review goal command check",
            "workspace:unit",
            "config:goal-review-test",
            acceptance,
            crate::goals::GoalBudget::default(),
            true,
        )
        .expect("goal");
        service
            .save(goal.clone(), None, "create:review-cmd")
            .expect("save");
        let turn_id = format!("turn:review-{label}");
        let identity = harness.instance_identity().with_turn(&turn_id);
        let (rev, saved) = service.read(&goal.goal_id).unwrap().unwrap();
        super::super::runner::record_goal_blocks(harness.store(), &identity, &saved, rev)
            .expect("record blocks");
        assert!(!pet_context::LiveBlocks::from_events(
            &harness
                .store()
                .read_all_events(&identity.session_id, &identity.branch_id)
                .unwrap()
        )
        .active()
        .is_empty());
        (root, saved, marker, turn_id, identity)
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_command_cancelled_mid_review_does_not_settle_unknown_or_leave_active() {
        use pet_store::tasks::EvaluatorBinding;

        let harness = harness("review-cmd-cancel");
        let store = harness.store().clone();
        let (root, goal, marker, turn_id, identity) =
            review_command_fixture(&harness, "cancel", false);
        let workspace = harness.config().workspace.clone();
        let digest = harness
            .goal_service()
            .workspace_state(&workspace)
            .unwrap()
            .digest;
        let request = crate::goals::evaluator::request_for(&store, &goal, &turn_id, &workspace);
        let closure = super::ReviewClosure::new(request, goal.revision, &digest).expect("closure");
        store
            .task_record_evaluator_binding(EvaluatorBinding {
                task_id: "evaluator:review-cancel-pending".into(),
                ..closure.binding.clone()
            })
            .expect("pending binding recorded");

        let cancel = pet_kernel::CancelToken::new();
        let review = super::ReviewRequest {
            criterion_revision: goal.revision,
            count_turn: false,
            verdict: crate::goals::evaluator::EvaluatorVerdict::Pass,
            coverage_judged: false,
            parent_turn_id: turn_id.clone(),
            workspace_digest: digest.clone(),
            subject_digest: digest.clone(),
            progress_materials: Vec::new(),
            progress_rubrics: Vec::new(),
            reviewed_materials: Vec::new(),
            cancel: cancel.clone(),
            registration: None,
            stopped: super::ReviewStop::Cancel,
            reviewer_unavailable: false,
            evaluator_id: "evaluator:review-test".into(),
            evaluator_evidence_ref: "blob:review-test".into(),
            reason: None,
        };
        let stopper = tokio::spawn(async move {
            for _ in 0..500 {
                if std::fs::read_to_string(&marker).is_ok_and(|text| !text.trim().is_empty()) {
                    cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
                    return;
                }
                tokio::time::sleep(std::time::Duration::from_millis(20)).await;
            }
            panic!("review slow command never wrote marker");
        });
        let observation = crate::goals::TurnObservation {
            turn_id: turn_id.clone(),
            attempt: 1,
            workspace_digest: digest.clone(),
            content_digest: String::new(),
            action_digest: "sha256:action".into(),
            artifact_digest: digest.clone(),
            new_facts_digest: "sha256:facts".into(),
            work_requests: 0,
            active_ms: 0,
            waiting_user: false,
            blocked: false,
            model_done: false,
            evidence: vec![],
        };
        let service = harness.goal_service();
        let judged = service
            .judge_observation(
                &goal.goal_id,
                observation,
                &workspace,
                &identity,
                Some(&digest),
                None,
                Some(review),
            )
            .await;
        let stop_result = stopper.await;
        assert!(
            stop_result.is_ok(),
            "stopper failed: {stop_result:?}; judged = {judged:?}"
        );

        let outcome = judged.map_err(|error| super::failed_review_error(&store, &closure, error));
        let rows = store.task_evaluator_bindings(&turn_id).unwrap();
        assert!(
            outcome.is_ok() && rows.iter().all(|row| row.verdict.as_deref() != Some("unknown")),
            "user cancellation must return Ok and write no Unknown verdict: outcome={outcome:?} rows={rows:?}"
        );
        let (_, current) = service.read(&goal.goal_id).unwrap().unwrap();
        assert_eq!(current.status, crate::goals::GoalStatus::Cancelled);
        assert!(
            pet_context::LiveBlocks::from_events(
                &store
                    .read_all_events(&identity.session_id, &identity.branch_id)
                    .unwrap()
            )
            .active()
            .is_empty(),
            "cancelled goal's blocks are retired"
        );

        let harness_root = harness.config().root.clone();
        drop(service);
        drop(store);
        drop(harness);
        let _ = std::fs::remove_dir_all(&root);
        let _ = std::fs::remove_dir_all(&harness_root);
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_non_cancel_command_error_in_review_still_settles_unknown() {
        use pet_store::tasks::EvaluatorBinding;

        let harness = harness("review-cmd-noncancel");
        let store = harness.store().clone();
        let (root, goal, _marker, turn_id, identity) =
            review_command_fixture(&harness, "noncancel", true);
        let workspace = harness.config().workspace.clone();
        let digest = harness
            .goal_service()
            .workspace_state(&workspace)
            .unwrap()
            .digest;
        let request = crate::goals::evaluator::request_for(&store, &goal, &turn_id, &workspace);
        let closure = super::ReviewClosure::new(request, goal.revision, &digest).expect("closure");
        store
            .task_record_evaluator_binding(EvaluatorBinding {
                task_id: "evaluator:review-noncancel-pending".into(),
                ..closure.binding.clone()
            })
            .expect("pending binding recorded");

        let review = super::ReviewRequest {
            criterion_revision: goal.revision,
            count_turn: false,
            verdict: crate::goals::evaluator::EvaluatorVerdict::Pass,
            coverage_judged: false,
            parent_turn_id: turn_id.clone(),
            workspace_digest: digest.clone(),
            subject_digest: digest.clone(),
            progress_materials: Vec::new(),
            progress_rubrics: Vec::new(),
            reviewed_materials: Vec::new(),
            cancel: pet_kernel::CancelToken::new(),
            registration: None,
            stopped: super::ReviewStop::Cancel,
            reviewer_unavailable: false,
            evaluator_id: "evaluator:review-test".into(),
            evaluator_evidence_ref: "blob:review-test".into(),
            reason: None,
        };
        let observation = crate::goals::TurnObservation {
            turn_id: turn_id.clone(),
            attempt: 1,
            workspace_digest: digest.clone(),
            content_digest: String::new(),
            action_digest: "sha256:action".into(),
            artifact_digest: digest.clone(),
            new_facts_digest: "sha256:facts".into(),
            work_requests: 0,
            active_ms: 0,
            waiting_user: false,
            blocked: false,
            model_done: false,
            evidence: vec![],
        };
        let service = harness.goal_service();
        let judged = service
            .judge_observation(
                &goal.goal_id,
                observation,
                &workspace,
                &identity,
                Some(&digest),
                None,
                Some(review),
            )
            .await;
        let outcome = judged.map_err(|error| super::failed_review_error(&store, &closure, error));
        assert!(
            outcome.is_err(),
            "non-cancel review Err still reports failure"
        );
        let rows = store.task_evaluator_bindings(&turn_id).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].state, "settled");
        assert_eq!(rows[0].verdict.as_deref(), Some("unknown"));
        let (_, current) = service.read(&goal.goal_id).unwrap().unwrap();
        assert_eq!(current.status, crate::goals::GoalStatus::Active);

        let harness_root = harness.config().root.clone();
        drop(service);
        drop(store);
        drop(harness);
        let _ = std::fs::remove_dir_all(&root);
        let _ = std::fs::remove_dir_all(&harness_root);
    }
}
