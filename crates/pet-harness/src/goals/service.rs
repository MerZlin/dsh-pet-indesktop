use std::path::Path;

use pet_kernel::canonical::{canonicalize, sha256_digest};
use pet_kernel::event::Verdict;
use pet_kernel::ports::{Verifier, VerifyContext, VerifyMode, VerifySpec};
use pet_kernel::Identity;
use pet_store::Store;
use serde_json::{json, Value};

use super::process_judge::ProcessRubricJudge;
use super::{
    AcceptanceSpec, CriterionKind, Evidence, GoalRecord, GoalStatus, Independence, ProofSource,
    TurnObservation,
};

pub trait RubricJudge: Send + Sync {
    fn judge<'a>(
        &'a self,
        criterion: &'a super::Criterion,
        rubric: &'a [u8],
        context: VerifyContext,
    ) -> pet_kernel::ports::BoxFut<'a, Result<pet_kernel::ports::VerificationOutcome, String>>;
}

pub struct GoalService {
    pub(super) store: Store,
    artifact_verifier: pet_loop::ArtifactVerifier,
    judges: std::collections::BTreeMap<String, std::sync::Arc<dyn RubricJudge>>,
    /// The walk bound this service's workspace digest uses. Defaults to the project's
    /// [`pet_tools::workspace_identity::FILE_LIMIT`]; stated here so a deployment (or a test)
    /// can narrow it instead of the bound being a constant nobody can exercise.
    workspace_file_limit: usize,
    /// The workspace a later attestation may re-read a reviewed file from. Set by the entry
    /// that owns a workspace (`HarnessGoalPort::with_harness`, or a caller that attests
    /// directly); a bare service has none, and a verdict about reviewed bytes cannot be
    /// confirmed without one.
    workspace_root: Option<std::path::PathBuf>,
}

impl GoalService {
    pub fn new(store: Store) -> Self {
        Self {
            store,
            artifact_verifier: pet_loop::ArtifactVerifier::new(),
            judges: std::collections::BTreeMap::new(),
            workspace_file_limit: pet_tools::workspace_identity::FILE_LIMIT,
            workspace_root: None,
        }
    }

    /// The workspace a later attestation may re-read reviewed files from.
    pub fn with_workspace_root(mut self, root: impl Into<std::path::PathBuf>) -> Self {
        self.workspace_root = Some(root.into());
        self
    }

    pub fn with_workspace_file_limit(mut self, limit: usize) -> Self {
        self.workspace_file_limit = limit.max(1);
        self
    }

    /// What this service's workspace digest measured, not only its digest string: `truncated`
    /// is a fact the caller has to state, because a prefix of a tree is not the tree.
    pub fn workspace_state(
        &self,
        root: &Path,
    ) -> Result<pet_tools::workspace_identity::WorkspaceDigest, String> {
        pet_tools::workspace_identity::digest_with_limit(root, self.workspace_file_limit)
    }

    pub fn with_artifact_verifier(mut self, verifier: pet_loop::ArtifactVerifier) -> Self {
        self.artifact_verifier = verifier;
        self
    }

    pub fn with_rubric_judge(
        mut self,
        reference: String,
        judge: std::sync::Arc<dyn RubricJudge>,
    ) -> Self {
        self.judges.insert(reference, judge);
        self
    }

    pub(super) fn validate_attestation_identity(&self, identity: &Identity) -> Result<(), String> {
        // A person's word is bound to the attempt that was judged, so a turn is required
        // here — and the sentence stays as it was, because the product maps it.
        if identity.turn_id.is_none() || self.validate_host_identity(identity).is_err() {
            return Err("manual attestation identity does not match this host".into());
        }
        Ok(())
    }

    /// Whether this identity names the machine this store belongs to, and names *which*
    /// fact disagreed when it does not.
    ///
    /// The turn is deliberately not part of it: writing a rubric happens while a goal is
    /// being created, which is outside any turn, while `attest_manual` requires one because
    /// it binds a person's word to the attempt that was judged. The session and branch are
    /// not compared either — the goal record carries neither, so there is no fact here to
    /// compare them against (see `goals/rpc.rs`).
    pub(super) fn validate_host_identity(&self, identity: &Identity) -> Result<(), String> {
        if identity.profile_id != self.store.profile_id() {
            return Err(format!(
                "profileId {} is not this store's {}",
                identity.profile_id,
                self.store.profile_id()
            ));
        }
        if identity.instance_epoch != self.store.instance_epoch() {
            return Err(format!(
                "instanceEpoch {} is not this instance's {}",
                identity.instance_epoch,
                self.store.instance_epoch()
            ));
        }
        if let Some(holder) = self.store.lease_holder() {
            if holder.instance_id != identity.instance_id {
                return Err(format!(
                    "instanceId {} does not hold this store's lease ({})",
                    identity.instance_id, holder.instance_id
                ));
            }
        }
        Ok(())
    }

    /// Lands every rubric text this acceptance carries and rewrites it into the pinned
    /// shape (`rubricRef` + `rubricSha`).
    ///
    /// Returns how many rubrics were landed; `0` means the acceptance pinned references
    /// only, which is the shape a client from before this path sends and which this method
    /// leaves untouched. Text is only written on behalf of the host itself, so an acceptance
    /// that offers text without an identity — or with one that names another machine — is
    /// refused before any bytes reach the store.
    ///
    /// `host_backend` is the backend this process was assembled for, when it has one: the
    /// interface has a single online backend, and a rubric authored by another backend is
    /// not this host's rubric.
    ///
    /// The landed rubrics come back as the put handles they are: the goal record that names
    /// `rubricRef` is written after this returns, so the caller adopts them once that write
    /// committed. A caller that dropped them early would leave the bytes collectable while
    /// the record about to name them is still being written.
    pub fn materialize_rubric_texts(
        &self,
        acceptance: &mut AcceptanceSpec,
        identity: Option<&Identity>,
        host_backend: Option<&str>,
    ) -> Result<Vec<pet_store::BlobPut>, super::RubricTextRefusal> {
        let offers_text = acceptance.criteria.iter().any(|criterion| {
            criterion
                .evidence
                .get(super::rubric_text::RUBRIC_TEXT_FIELD)
                .is_some()
        });
        if !offers_text {
            return Ok(Vec::new());
        }
        let identity = identity.ok_or(super::RubricTextRefusal::IdentityRequired)?;
        self.validate_host_identity(identity)
            .map_err(super::RubricTextRefusal::IdentityMismatch)?;
        if let Some(expected) = host_backend {
            if identity.backend_id != expected {
                return Err(super::RubricTextRefusal::IdentityMismatch(format!(
                    "backendId {} is not this host's {expected}",
                    identity.backend_id
                )));
            }
        }
        let mut landed = Vec::new();
        for criterion in &mut acceptance.criteria {
            if let Some(put) =
                super::rubric_text::materialize(&self.store, &mut criterion.evidence)?
            {
                landed.push(put);
            }
        }
        Ok(landed)
    }

    pub fn attest_manual(
        &self,
        goal_id: &str,
        expected_revision: u64,
        criterion_id: &str,
        digest: &str,
        attempt: u64,
        mutation: &str,
    ) -> Result<GoalRecord, String> {
        self.attest_manual_record(
            goal_id,
            expected_revision,
            criterion_id,
            digest,
            attempt,
            (mutation, Value::Null),
        )
    }

    pub(super) fn attest_manual_record(
        &self,
        goal_id: &str,
        expected_revision: u64,
        criterion_id: &str,
        digest: &str,
        attempt: u64,
        attestation: (&str, Value),
    ) -> Result<GoalRecord, String> {
        let (mutation, detail) = attestation;
        let (version, mut goal) = self.read(goal_id)?.ok_or("unknown goal")?;
        if version != expected_revision
            || matches!(goal.status, GoalStatus::Completed | GoalStatus::Cancelled)
        {
            return Err("goal revision conflict or terminal goal".into());
        }
        if !goal.acceptance.criteria.iter().any(|criterion| {
            criterion.id == criterion_id && criterion.kind == CriterionKind::Manual
        }) {
            return Err("unknown manual criterion".into());
        }
        // A person's word closes the manual remainder, never the machine work: while a
        // required machine criterion still has no passing evidence the goal is not waiting on
        // a person, and this click would park it mid-work.
        let pending_machine: Vec<String> =
            goal.acceptance
                .uncovered(&goal.evidence, goal.revision)
                .into_iter()
                .filter(|id| id != criterion_id)
                .filter(|id| {
                    goal.acceptance.criteria.iter().any(|criterion| {
                        &criterion.id == id && criterion.kind != CriterionKind::Manual
                    })
                })
                .collect();
        if !pending_machine.is_empty() {
            return Err(format!(
                "criterion {} still has no passing evidence: a manual attestation cannot close \
                 the goal before the machine criteria do",
                pending_machine.join(", ")
            ));
        }
        // The completion proposal is what makes the ask timely. A goal that has not run yet
        // has nothing to propose, so the basis-turn confirmation stays legal.
        if !goal.consumed_turns.is_empty() && goal.completion_proposals == 0 {
            return Err(
                "the model has not proposed completion: attest after the work is proposed as done"
                    .into(),
            );
        }
        // The attestation answers a state that was judged, so the digest and the attempt it
        // names have to be that state. A card read before the workspace moved, or a client
        // that guesses the attempt, would otherwise bind a person's word to a tree or a try
        // nobody judged — and the goal would never see its own proof.
        let judged = goal
            .evidence
            .iter()
            .find(|item| item.criterion_id == criterion_id && item.goal_revision == goal.revision);
        if let Some(judged) = judged {
            if judged.workspace_digest != digest {
                return Err(
                    "this attestation names a workspace that was not judged at this revision; \
                     reload the card before confirming"
                        .into(),
                );
            }
            if judged.attempt != attempt {
                return Err(
                    "this attestation names an attempt that was not judged at this revision; \
                     reload the card before confirming"
                        .into(),
                );
            }
        }
        // Owned until `save` below writes the record whose evidence names this digest.
        let blob = self
            .store
            .put_blob_owned(
                canonicalize(&json!({"passed":true,"status":"user_attested",
            "reason":"accepted by the user; not independently verified",
            "identity":detail["identity"],"confirmationText":detail["confirmationText"]}))
                .map_err(|error| error.to_string())?
                .as_bytes(),
            )
            .map_err(|error| error.to_string())?;
        goal.evidence
            .retain(|item| item.criterion_id != criterion_id);
        goal.evidence.push(Evidence {
            criterion_id: criterion_id.into(),
            goal_revision: goal.revision,
            workspace_digest: digest.into(),
            attempt,
            evidence_ref: blob.digest().to_string(),
            independence: Independence::UserAttested,
            passed: true,
            proof_source: None,
        });
        goal.uncovered = goal.acceptance.uncovered(&goal.evidence, goal.revision);
        // With the manual remainder attested, the goal is judged like any other: every
        // required criterion now has a passing proof of its own kind, so it completes — and
        // the sentence says which proofs were a person's word rather than machine-verified.
        // An acceptance the host handed to an independent evaluator is not closed by a
        // person's attestation either: the machine criteria still need that verdict.
        // A reviewed artifact can only be held to the bytes the evaluator read by re-reading
        // them. A service that was handed no workspace cannot do that; an empty path resolves
        // to nothing, so the verdict is not accepted — the honest answer for a reader that
        // cannot look.
        let workspace = self
            .workspace_root
            .as_deref()
            .unwrap_or_else(|| Path::new(""));
        let coverage_accepted = goal.review_coverage_accepted(workspace, digest);
        let covered = goal
            .acceptance
            .covered(&goal.evidence, goal.revision, digest, attempt)
            && coverage_accepted;
        if covered {
            let sentence = goal.covered_sentence();
            goal.status = GoalStatus::Completed;
            goal.last_decision = super::fold::GoalDecision::Complete;
            goal.next_action = sentence;
        } else if goal.review_coverage_required() && !coverage_accepted {
            goal.status = GoalStatus::WaitingReview;
            goal.last_decision = super::fold::GoalDecision::AskUser;
            goal.next_action =
                "the independent evaluator has not accepted this revision's work; the goal cannot \
                 complete on an attestation alone"
                    .into();
        } else {
            let (status, decision, next_action) =
                goal.settled_verdict(&goal.uncovered).unwrap_or_else(|| {
                    (
                        if goal.status == GoalStatus::WaitingReview {
                            GoalStatus::WaitingReview
                        } else {
                            GoalStatus::WaitingUser
                        },
                        super::fold::GoalDecision::AskUser,
                        format!(
                            "manual criterion {} still awaits the user's attestation",
                            goal.uncovered.join(", ")
                        ),
                    )
                });
            goal.status = status;
            goal.last_decision = decision;
            goal.next_action = next_action;
        }
        self.save(goal.clone(), Some(version), mutation)?;
        blob.adopt();
        Ok(goal)
    }

    pub fn read(&self, goal_id: &str) -> Result<Option<(u64, GoalRecord)>, String> {
        let Some(row) = self
            .store
            .goal_read(goal_id)
            .map_err(|error| error.to_string())?
        else {
            return Ok(None);
        };
        let goal = self.decode_goal(row.document)?;
        Ok(Some((row.revision, goal)))
    }

    /// Every goal record this store holds, newest revision of each.
    pub fn list(&self, limit: u32) -> Result<Vec<(u64, GoalRecord)>, String> {
        self.store
            .goal_list(limit)
            .map_err(|error| error.to_string())?
            .into_iter()
            .map(|row| {
                let goal = self.decode_goal(row.document)?;
                Ok((row.revision, goal))
            })
            .collect()
    }

    /// Every goal this workspace owns, bounded by `limit`. The workspace filter is applied
    /// before the page, so a page of another workspace's goals cannot hide this one's.
    pub fn list_for_workspace(
        &self,
        workspace_id: &str,
        limit: u32,
    ) -> Result<Vec<(u64, GoalRecord)>, String> {
        self.store
            .goal_list_for_workspace(workspace_id, limit)
            .map_err(|error| error.to_string())?
            .into_iter()
            .map(|row| {
                let goal = self.decode_goal(row.document)?;
                Ok((row.revision, goal))
            })
            .collect()
    }

    /// The same page before evidence hydration, for the restart pass: it only needs status
    /// and unsettled attempts to decide which records to touch, and a goal that needs no
    /// settlement reads no evidence blob.
    pub(super) fn list_for_workspace_before_hydration(
        &self,
        workspace_id: &str,
        limit: u32,
    ) -> Result<Vec<(u64, GoalRecord)>, String> {
        self.store
            .goal_list_for_workspace(workspace_id, limit)
            .map_err(|error| error.to_string())?
            .into_iter()
            .map(|row| {
                let goal = Self::decode_goal_document(row.document)?;
                Ok((row.revision, goal))
            })
            .collect()
    }

    fn decode_goal_document(document: Value) -> Result<GoalRecord, String> {
        serde_json::from_value(document).map_err(|error| error.to_string())
    }

    fn decode_goal(&self, document: Value) -> Result<GoalRecord, String> {
        let mut goal = Self::decode_goal_document(document)?;
        // A terminal goal's history is not reopened: its stored uncovered list is final and
        // no completion judgement reads its evidence again.
        if matches!(goal.status, GoalStatus::Completed | GoalStatus::Cancelled) {
            return Ok(goal);
        }
        self.hydrate_proof_sources(&mut goal);
        // Derived from the evidence; recomputed after hydration so a legacy v5 proof that no
        // longer covers under v6 is named as uncovered instead of reading as complete.
        goal.uncovered = goal.acceptance.uncovered(&goal.evidence, goal.revision);
        Ok(goal)
    }

    /// Recovers the verifier identity of legacy records that actually need a compatibility
    /// judgement.
    ///
    /// A stored evidence item's `evidenceRef` names the blob whose `result.verifier` block
    /// carried `verifierId` and `implementationVersion` all along. Reading it here keeps an
    /// old v5 command result distinguishable (re-run) from an old v1 artifact result
    /// (compatible) and from a non-verification attestation/evaluator record. Only a passing,
    /// machine-independence proof for a required non-manual criterion at this revision can
    /// affect coverage, and a proof that already carries `proofSource` needs no fallback. A
    /// missing/unreadable blob leaves the source absent, which the completion gate treats
    /// conservatively.
    fn hydrate_proof_sources(&self, goal: &mut GoalRecord) {
        let criteria: std::collections::BTreeMap<String, (CriterionKind, bool)> = goal
            .acceptance
            .criteria
            .iter()
            .map(|criterion| (criterion.id.clone(), (criterion.kind, criterion.required)))
            .collect();
        for item in &mut goal.evidence {
            if item.proof_source.is_some()
                || !item.passed
                || item.independence != Independence::Machine
                || item.goal_revision != goal.revision
                || item.evidence_ref.trim().is_empty()
            {
                continue;
            }
            let Some((kind, required)) = criteria.get(&item.criterion_id) else {
                continue;
            };
            if *kind == CriterionKind::Manual || !*required {
                continue;
            }
            let reference = item
                .evidence_ref
                .strip_prefix("blob:")
                .unwrap_or(&item.evidence_ref);
            let Ok(bytes) = self.store.get_blob(reference) else {
                continue;
            };
            let Ok(result) = serde_json::from_slice::<Value>(&bytes) else {
                continue;
            };
            item.proof_source = ProofSource::from_evidence_result(&result);
        }
    }

    pub fn save(
        &self,
        goal: GoalRecord,
        expected_revision: Option<u64>,
        mutation_id: &str,
    ) -> Result<(), String> {
        let document = serde_json::to_value(&goal).map_err(|error| error.to_string())?;
        if self
            .store
            .goal_save(&goal.goal_id, expected_revision, mutation_id, document)
            .map_err(|error| error.to_string())?
        {
            Ok(())
        } else {
            Err("goal revision conflict; reload before retrying".into())
        }
    }

    /// Save a continuation admission and its turn row in one transaction. This is the
    /// write that makes a crash between "budget reserved" and "turn started" impossible:
    /// both rows commit together, and the turn row is what recovery can read afterwards.
    #[allow(clippy::too_many_arguments)]
    pub fn save_with_turn_start(
        &self,
        goal: GoalRecord,
        expected_revision: Option<u64>,
        mutation_id: &str,
        turn_id: &str,
        session_id: &str,
        branch_id: &str,
        submission_id: Option<&str>,
    ) -> Result<(), String> {
        let document = serde_json::to_value(&goal).map_err(|error| error.to_string())?;
        let saved = self
            .store
            .goal_admit(
                &goal.goal_id,
                expected_revision,
                mutation_id,
                document,
                turn_id,
                session_id,
                branch_id,
                submission_id,
                &pet_kernel::time::now_rfc3339_millis(),
            )
            .map_err(|error| error.to_string())?;
        if saved {
            Ok(())
        } else {
            Err("goal revision conflict; reload before retrying".into())
        }
    }

    pub fn update_acceptance(
        &self,
        goal_id: &str,
        expected: u64,
        acceptance: AcceptanceSpec,
        mutation: &str,
    ) -> Result<GoalRecord, String> {
        acceptance.validate()?;
        acceptance.require_effective()?;
        let (revision, mut goal) = self.read(goal_id)?.ok_or("unknown goal")?;
        if revision != expected {
            return Err("goal revision conflict".into());
        }
        if matches!(goal.status, GoalStatus::Completed | GoalStatus::Cancelled) {
            return Err("terminal goals cannot be edited".into());
        }
        goal.revision = goal
            .revision
            .checked_add(1)
            .ok_or("goal revision exhausted")?;
        goal.acceptance = acceptance;
        goal.evidence.clear();
        // A verdict is about the acceptance it was asked to judge; the changed one has not
        // been reviewed, and the revision bump alone would leave a stale fact on the record.
        goal.last_review = None;
        // A formal goal revision is the only reset for a Local goal's coverage obligation.
        goal.coverage_obligation = false;
        goal.uncovered = goal.acceptance.uncovered(&goal.evidence, goal.revision);
        // A changed acceptance is a new question: the stagnation window belongs to the old one.
        goal.idle_turns = 0;
        goal.progress_window.clear();
        goal.status = GoalStatus::Paused;
        goal.next_action = "review changed acceptance and resume".into();
        self.save(goal.clone(), Some(revision), mutation)?;
        Ok(goal)
    }

    pub async fn evaluate_turn(
        &self,
        goal_id: &str,
        turn: TurnObservation,
        workspace: &Path,
        identity: &Identity,
    ) -> Result<GoalRecord, String> {
        self.evaluate_observation(goal_id, turn, workspace, identity, None, None)
            .await
    }

    /// Judges one finished turn.
    ///
    /// `before` is the studio digest the caller already measured after the turn ran (the goal
    /// runner measures it to build the observation). Taking it avoids walking the whole tree a
    /// second time for the same instant; `None` means the caller has no such fact and this
    /// method measures it. The post-judgement walk is always taken here: it is what notices a
    /// check that changed the tree it was verifying.
    pub(super) async fn evaluate_observation(
        &self,
        goal_id: &str,
        turn: TurnObservation,
        workspace: &Path,
        identity: &Identity,
        before: Option<&str>,
        checks: Option<std::collections::BTreeMap<String, Value>>,
    ) -> Result<GoalRecord, String> {
        self.judge_observation(goal_id, turn, workspace, identity, before, checks, None)
            .await
    }

    #[allow(clippy::too_many_arguments)]
    pub(super) async fn judge_observation(
        &self,
        goal_id: &str,
        mut turn: TurnObservation,
        workspace: &Path,
        identity: &Identity,
        before: Option<&str>,
        checks: Option<std::collections::BTreeMap<String, Value>>,
        review: Option<super::review::ReviewRequest>,
    ) -> Result<GoalRecord, String> {
        let (revision, mut goal) = self.read(goal_id)?.ok_or("unknown goal")?;
        if goal.consumed_turns.contains(&turn.turn_id)
            || goal.last_turn_id.as_ref() == Some(&turn.turn_id)
        {
            return Ok(goal);
        }
        if goal.status != GoalStatus::Active {
            return Err("goal is not active".into());
        }
        if identity.profile_id != self.store.profile_id()
            || identity.turn_id.as_deref() != Some(&turn.turn_id)
        {
            return Err("goal verification identity mismatch".into());
        }
        if let Some(review) = &review {
            if review.criterion_revision != goal.revision
                || !review.count_turn && goal.has_unsettled_attempts()
            {
                return Err("goal acceptance or ownership changed before review".into());
            }
            turn.model_done = true;
        }
        goal.acceptance.validate()?;
        turn.evidence.clear();
        let mut failures = Vec::new();
        let measured = if before.is_none() || turn.content_digest.is_empty() {
            Some(self.workspace_state(workspace)?)
        } else {
            None
        };
        let before = match before {
            Some(digest) => digest.to_string(),
            None => measured
                .as_ref()
                .map(|state| state.digest.clone())
                .unwrap_or_default(),
        };
        if turn.content_digest.is_empty() {
            if let Some(state) = &measured {
                turn.content_digest = state.content_digest.clone();
            }
        }
        turn.workspace_digest = before.clone();
        if let Some(review) = &review {
            // The review is landed under the tree the caller measured. The evaluator's own
            // snapshot digest — the bytes its verdict actually read — travels in that
            // verdict's record and event; this check is about the tree the evidence is
            // recorded under, which is a different fact.
            if review.workspace_digest != before {
                return Err("the judged tree changed before the review landed".into());
            }
            // A verdict is about one turn. Landing it on another turn's observation would let
            // an old PASS stand beside new evidence.
            if review.parent_turn_id != turn.turn_id {
                return Err("this review belongs to another turn than the one being judged".into());
            }
        }
        // Every evidence blob landed below owns its digest until the goal record that names
        // it is saved after the fold: a collection in that window would leave the record
        // pointing at bytes nobody can read.
        let mut evidence_puts: Vec<pet_store::BlobPut> = Vec::new();
        let cancel = review
            .as_ref()
            .map(|request| request.cancel.clone())
            .unwrap_or_default();
        for criterion in &goal.acceptance.criteria {
            let verification_id = format!(
                "verification:goal-{}-{}",
                pet_kernel::time::now_epoch_millis(),
                turn.evidence.len()
            );
            let mut result: Value = match criterion.kind {
                CriterionKind::Check => {
                    // A stopped turn starts no new command. The loop checks the token before
                    // **every** check, not only before the first: a stop that lands while an
                    // earlier check runs must not be followed by the next one. The final
                    // decision below reads the same token, so "no command after the stop" and
                    // "the stop wins" are the same fact.
                    match checks.as_ref().and_then(|all| all.get(&criterion.id)) {
                        Some(outcome) => outcome.clone(),
                        None if stopped(review.as_ref()) => json!({
                            "passed": false,
                            "reason": "the turn was stopped before this check started",
                        }),
                        None if checks.is_none() => {
                            match super::check::run(
                                criterion,
                                workspace,
                                identity,
                                verification_id,
                                cancel.clone(),
                            )
                            .await
                            {
                                Ok(outcome) => super::check::evidence(&outcome),
                                // A stop that landed while the command ran settles below in the
                                // unified `cancelled` branch (its stop status, review cleared,
                                // blocks retired) instead of escaping as an unjudged turn or a
                                // failed review. Errors without cancellation still return.
                                Err(_) if cancel.is_cancelled() => break,
                                Err(reason) => return Err(reason),
                            }
                        }
                        None => {
                            json!({"passed":false,"reason":"check was not reached in this turn"})
                        }
                    }
                }
                CriterionKind::Artifact => {
                    match self
                        .evaluate_artifact(
                            criterion,
                            workspace,
                            identity,
                            verification_id,
                            cancel.clone(),
                        )
                        .await
                    {
                        Ok(result) => result,
                        Err(reason) => {
                            json!({"passed":false,"status":"artifact_unproven","reason":reason})
                        }
                    }
                }
                CriterionKind::Rubric => {
                    // A reviewed goal's rubric is judged by the independent evaluator, in its
                    // own context and against the material on disk. Re-running the judge here,
                    // inside the harness that produced the work, was the self-certification
                    // this replaces. A goal judged without a review request keeps the pinned
                    // judge: nothing asked for a second opinion, and a criterion that never
                    // requested one must keep the judge it declared.
                    match review.as_ref() {
                        Some(review) => json!({
                            "passed": review.verdict.is_pass(),
                            "status": "independent_evaluator",
                            "verdict": review.verdict.as_str(),
                            "reason": review.reason,
                            "evaluatorId": review.evaluator_id,
                            "evaluatorEvidenceRef": review.evaluator_evidence_ref,
                        }),
                        // An acceptance the host handed to the evaluator has no in-harness
                        // judge to fall back to: running the pinned one would be the producer
                        // certifying its own work, and the goal would then complete without a
                        // verdict. The criterion stays unproven until a review lands.
                        None if goal.evaluator_judged() => json!({
                            "passed": false,
                            "status": "evaluator_required",
                            "reason": "this acceptance is judged by the independent evaluator; \
                                       the in-harness judge cannot stand in for its verdict",
                        }),
                        None => {
                            match self
                                .evaluate_rubric(
                                    criterion,
                                    workspace,
                                    identity,
                                    verification_id,
                                    cancel.clone(),
                                )
                                .await
                            {
                                Ok(result) => result,
                                Err(reason) => {
                                    json!({"passed":false,"status":"judge_unavailable","reason":reason})
                                }
                            }
                        }
                    }
                }
                CriterionKind::Manual => {
                    // A person's attestation is not a per-turn measurement, so rebuilding this
                    // turn's evidence must not erase it: a turn that judges the same revision
                    // carries the attestation forward, and only a revision change retires it.
                    if let Some(attested) = goal.evidence.iter().find(|item| {
                        item.criterion_id == criterion.id
                            && item.goal_revision == goal.revision
                            && item.passed
                            && item.independence == Independence::UserAttested
                    }) {
                        turn.evidence.push(attested.clone());
                        continue;
                    }
                    json!({"passed":false,"status":"waiting_user","independence":"user_attested",
                        "reason":"manual acceptance requires an explicit user attestation; never verified"})
                }
            };
            // The bytes finally accepted have to be the bytes the reviewer read. The artifact
            // verifier proves the write this turn made; the review proves a snapshot taken
            // around the same time. A deliverable that differs between those two readings is
            // not vouched for by the verdict, whatever the verdict said.
            if let Some(review) = &review {
                if let Some(reviewed) = review
                    .reviewed_materials
                    .iter()
                    .find(|material| material.criterion_id == criterion.id)
                {
                    if result["passed"] == true
                        && result["artifactDigest"].as_str() != Some(reviewed.digest.as_str())
                    {
                        result = json!({
                            "passed": false,
                            "status": "artifact_not_reviewed",
                            "reason": "the artifact accepted here is not the artifact the independent evaluator read: their digests differ",
                            "artifactDigest": result["artifactDigest"],
                            "reviewedDigest": reviewed.digest,
                        });
                    }
                }
            }
            if result["passed"] != true {
                if let Some(reason) = result["reason"].as_str() {
                    failures.push(format!("{}: {reason}", criterion.id));
                }
            }
            let proof_source = ProofSource::from_evidence_result(&result);
            let blob = self
                .store
                .put_blob_owned(
                    canonicalize(&result)
                        .map_err(|error| error.to_string())?
                        .as_bytes(),
                )
                .map_err(|error| error.to_string())?;
            turn.evidence.push(Evidence {
                criterion_id: criterion.id.clone(),
                goal_revision: goal.revision,
                workspace_digest: before.clone(),
                attempt: turn.attempt,
                evidence_ref: blob.digest().to_string(),
                independence: criterion.independence,
                passed: result["passed"] == true,
                proof_source,
            });
            evidence_puts.push(blob);
        }
        // The reviewed files are re-read by their own paths, after every asynchronous check has
        // finished and before the fold. The workspace walk below cannot answer this: it skips
        // ignored directories, so an artifact under one could be verified, then rewritten by a
        // later check, and still leave the walk's digest unchanged. A verdict about bytes that
        // are no longer there is void, and so is the evidence it vouched for. One rule with
        // attestation and resume: `changed_materials` resolves, reads and hashes the same way.
        // Needed again below, after the fold's inputs are read, so it cannot live inside a
        // review-only scope; no review means no reviewed material to invalidate.
        let material_changed = match &review {
            Some(review) => {
                let pairs: Vec<(String, String)> = review
                    .reviewed_materials
                    .iter()
                    .map(|material| (material.path.clone(), material.digest.clone()))
                    .collect();
                super::evaluator::changed_materials(workspace, &pairs)
            }
            None => Vec::new(),
        };
        if !material_changed.is_empty() {
            failures.push(format!(
                "the reviewed material changed after its checks ran ({}): the review and this turn's evidence are void",
                material_changed.join(", ")
            ));
            for item in &mut turn.evidence {
                item.passed = false;
            }
        }
        let after = self.workspace_state(workspace)?;
        if after.digest != before {
            failures.push("workspace changed during acceptance; all evidence invalidated".into());
            for item in &mut turn.evidence {
                item.passed = false;
            }
        }
        // The stop is decided at the same point the entry closes, and under the registry lock:
        // `close` answers whether a stop had landed by the moment the review froze its decision.
        // Reading the token alone left a window in which a stop that arrived after the read but
        // before the entry was gone returned `NotAttached` and the goal completed anyway.
        let cancelled = match review.as_ref() {
            Some(request) => {
                let closed = request
                    .registration
                    .as_ref()
                    .is_some_and(|registration| registration.close());
                closed || request.cancel.is_cancelled()
            }
            None => false,
        };
        if cancelled {
            for item in &mut turn.evidence {
                item.passed = false;
            }
        }
        goal.fold_observation(
            turn.clone(),
            review.as_ref().is_none_or(|request| request.count_turn),
            review.as_ref(),
        )?;
        if !failures.is_empty() {
            goal.next_action
                .push_str(&format!("; {}", failures.join("; ")));
        }
        // A digest over a prefix of the tree is not the tree. The walk stops at a stated
        // bound, so the goal says what that bound means for this evidence instead of letting
        // "fresh" quietly mean "fresh inside the first N files".
        if let Some(note) = after.scope_note() {
            goal.next_action.push_str(&format!("; {note}"));
        }
        // The turn's review and the goal save are one ordered step: the verdict was submitted
        // before this line, so a stop that landed while the acceptance was still being checked
        // wins over whatever the fold decided. A stopped turn's verdict is not a reusable pass
        // (`last_review` is cleared) and its result is the entry's own stop status — not only
        // `completed` is affected: a reviewer DONE followed by a slow check could otherwise
        // park the goal in `waiting_review` and let an attestation finish stopped work.
        if cancelled || !material_changed.is_empty() {
            goal.last_review = None;
        }
        if cancelled {
            let stopped = review
                .as_ref()
                .map(|request| request.stopped)
                .unwrap_or(super::review::ReviewStop::Cancel);
            let (status, decision, sentence) = match stopped {
                super::review::ReviewStop::Cancel => (
                    GoalStatus::Cancelled,
                    super::fold::GoalDecision::Cancelled,
                    "cancelled by user; this turn's review was stopped and its verdict is not reused",
                ),
                super::review::ReviewStop::Pause => (
                    GoalStatus::Paused,
                    super::fold::GoalDecision::Pause,
                    "the continuation was stopped; its review is void and its verdict is not reused, resume to continue",
                ),
            };
            goal.status = status;
            goal.last_decision = decision;
            goal.next_action = sentence.into();
        }
        self.save(
            goal.clone(),
            Some(revision),
            &format!("goal-observation:{goal_id}:{}", turn.turn_id),
        )?;
        // The saved record is the reference for every evidence digest this turn landed.
        for put in evidence_puts {
            put.adopt();
        }
        // The status is durable before the facts it ends are withdrawn: retirement is what
        // later requests read, and a block withdrawn ahead of the record would leave the
        // conversation without its goal while the goal still claimed to be running.
        super::runner::retire_goal_blocks(&self.store, identity, &goal)?;
        Ok(goal)
    }

    async fn evaluate_rubric(
        &self,
        criterion: &super::Criterion,
        workspace: &Path,
        identity: &Identity,
        verification_id: String,
        cancel: pet_kernel::CancelToken,
    ) -> Result<Value, String> {
        let spec = &criterion.evidence;
        let reference = spec["judgeRef"].as_str().ok_or("missing judgeRef")?;
        let configured;
        let judge: &dyn RubricJudge = if let Some(judge) = self.judges.get(reference) {
            judge.as_ref()
        } else {
            let path = self.store.root().join("goal-judges.json");
            let bytes = std::fs::read(path).map_err(|error| {
                format!("independent judge backend {reference} is not registered: {error}")
            })?;
            let mut judges: std::collections::BTreeMap<String, ProcessRubricJudge> =
                serde_json::from_slice(&bytes)
                    .map_err(|error| format!("invalid host goal-judges.json: {error}"))?;
            configured = judges.remove(reference).ok_or_else(|| {
                format!("independent judge backend {reference} is not registered")
            })?;
            &configured
        };
        let rubric_ref = spec["rubricRef"].as_str().ok_or("missing rubricRef")?;
        let rubric = self
            .store
            .get_blob(rubric_ref.strip_prefix("blob:").unwrap_or(rubric_ref))
            .map_err(|error| format!("rubricRef cannot be read: {error}"))?;
        if spec["rubricSha"].as_str() != Some(sha256_digest(&rubric).as_str()) {
            return Err("rubricSha does not match rubricRef bytes".into());
        }
        let context = VerifyContext {
            turn_id: identity.turn_id.clone().ok_or("missing turn")?,
            verification_id,
            workspace_root: workspace.into(),
            target: identity.clone(),
            spec: VerifySpec {
                mode: VerifyMode::Command,
                command: vec![],
                cwd: workspace.into(),
                expect_exit_code: 0,
                expect_file: None,
                expect_digest: None,
                artifacts: vec![],
            },
            cancel,
        };
        let outcome = judge.judge(criterion, &rubric, context).await?;
        if !matches!(
            outcome.independence,
            pet_kernel::VerifierIndependence::SeparateProcess
                | pet_kernel::VerifierIndependence::SeparateHost
        ) {
            return Err("rubric judge did not provide independent machine evidence".into());
        }
        Ok(
            json!({"passed":outcome.verdict == Verdict::Verified,"status":"judged","reason":"independent pinned rubric evaluated; deterministic criteria remain mandatory","rubricRef":rubric_ref,"rubricSha":spec["rubricSha"],"judgeRef":reference,"result":outcome.result}),
        )
    }

    async fn evaluate_artifact(
        &self,
        criterion: &super::Criterion,
        workspace: &Path,
        identity: &Identity,
        verification_id: String,
        cancel: pet_kernel::CancelToken,
    ) -> Result<Value, String> {
        let root = workspace
            .canonicalize()
            .map_err(|error| error.to_string())?;
        let path = root
            .join(
                criterion.evidence["path"]
                    .as_str()
                    .ok_or("missing artifact path")?,
            )
            .canonicalize()
            .map_err(|error| format!("artifact path cannot be read: {error}"))?;
        if !path.starts_with(&root) {
            return Err("artifact path is outside this workspace".into());
        }
        let expect = criterion.evidence["expect"]
            .as_object()
            .ok_or("invalid artifact expect")?;
        for key in expect.keys() {
            if !pet_tools::goal_criteria::ARTIFACT_EXPECT_KEYS.contains(&key.as_str()) {
                return Err(format!(
                    "artifact expectation {key} is unsupported by this backend"
                ));
            }
        }
        let events = self
            .store
            .read_all_events(&identity.session_id, &identity.branch_id)
            .map_err(|error| error.to_string())?;
        let same_turn = |other: &Identity| {
            other.profile_id == identity.profile_id
                && other.instance_id == identity.instance_id
                && other.instance_epoch == identity.instance_epoch
                && other.backend_id == identity.backend_id
                && other.session_id == identity.session_id
                && other.branch_id == identity.branch_id
                && other.turn_id == identity.turn_id
        };
        // Two sources, kept apart on purpose. A write states the bytes *it* wrote; an
        // execution states the difference *it* measured. Both are claims about the same
        // path, and the one that lands last is not therefore the truer one — so a write's
        // recorded digest is not cancelled by an execution in the same turn, nor the other
        // way round. The write wins when both exist because it names the exact bytes it
        // wrote to this exact path, while an execution's summary is the diff of a scan.
        let mut written = None;
        let mut attributed = None;
        // Why an execution in this turn states nothing usable for this path. Kept as prose
        // because the refusal is where a reader learns which fact was missing.
        let mut execution_gap: Option<String> = None;
        for event in &events {
            if !same_turn(&event.identity)
                || event.category != pet_kernel::Category::ToolResult
                || event.payload["outcome"] != "succeeded"
            {
                continue;
            }
            let operation = &event.payload["operationId"];
            let call = events.iter().find(|call| {
                same_turn(&call.identity)
                    && call.category == pet_kernel::Category::ToolCall
                    && call.payload["operationId"] == *operation
            });
            let Some(call) = call else {
                continue;
            };
            let tool = call.payload["toolName"].as_str().unwrap_or_default();
            if tool == "exec.run" {
                match execution_summary_finding(&event.payload["artifacts"], &root, &path) {
                    SummaryFinding::Confirmed(digest) => attributed = Some(digest),
                    SummaryFinding::Missing(gap) => execution_gap = Some(gap),
                }
                continue;
            }
            if !matches!(tool, "fs.write" | "doc.replace") {
                continue;
            }
            let Some(target) = call.payload["target"]["normalizedTarget"].as_str() else {
                continue;
            };
            if std::path::Path::new(target).canonicalize().ok().as_ref() != Some(&path) {
                continue;
            }
            let reference = event.payload["outputRef"]["digest"]
                .as_str()
                .ok_or("artifact write has no durable output")?;
            let bytes = self
                .store
                .get_blob(reference)
                .map_err(|error| error.to_string())?;
            let observed = if tool == "doc.replace" {
                let report: Value =
                    serde_json::from_slice(&bytes).map_err(|error| error.to_string())?;
                let reported_path = report["path"]
                    .as_str()
                    .ok_or("document result has no path")?;
                if Path::new(reported_path).canonicalize().ok().as_ref() != Some(&path) {
                    return Err("document result path does not match artifact".into());
                }
                report["revisionAfter"]
                    .as_str()
                    .ok_or("document result has no full content digest")?
                    .to_string()
            } else {
                // **The first line**, not the whole answer. A write's answer has always been
                // the content digest the caller reads (D4.5-A4), and since Verify-on-Write
                // (`crates/pet-tools/src/verify_on_write.rs`) that line may be followed by
                // what the check found in the file it just wrote. The digest is still the
                // first line and still the whole of what this path needs: the lines after it
                // are a finding about the bytes, never a second digest. Reading the whole
                // blob as one digest is what made a file with a syntax error "unproven" —
                // two facts (the bytes it wrote, the syntax it has) collapsed into one
                // failure.
                String::from_utf8(bytes)
                    .map_err(|error| error.to_string())?
                    .lines()
                    .next()
                    .unwrap_or_default()
                    .to_string()
            };
            if !pet_kernel::canonical::is_digest(&observed) {
                return Err("artifact write has no full content digest".into());
            }
            written = Some(observed);
        }
        let Some(digest) = written.or(attributed) else {
            if let Some(gap) = execution_gap {
                return Err(format!(
                    "exec.run ran in this turn but its durable per-file summary does not \
                     establish {path}: {gap}. Nothing else in this turn recorded a digest for \
                     this path, so the artifact stays unproven — prior turns cannot supply \
                     evidence, and the command's stdout is not artifact evidence",
                    path = pet_kernel::paths::display_path(&path),
                ));
            }
            return Err(
                "no fresh artifact write in this turn/workspace; prior turns cannot supply evidence"
                    .into(),
            );
        };
        let size = std::fs::metadata(&path)
            .map_err(|error| error.to_string())?
            .len();
        if expect
            .get("exists")
            .is_some_and(|value| value != &json!(true))
            || expect
                .get("sha256")
                .is_some_and(|value| value.as_str() != Some(&digest))
            || expect
                .get("sizeMin")
                .is_some_and(|value| value.as_u64().is_none_or(|min| size < min))
        {
            return Err(
                "artifact does not satisfy declared exists/sha256/sizeMin expectations".into(),
            );
        }
        let outcome = self
            .artifact_verifier
            .verify(VerifyContext {
                turn_id: identity.turn_id.clone().ok_or("missing turn")?,
                verification_id,
                workspace_root: root.clone(),
                target: identity.clone(),
                spec: VerifySpec {
                    mode: VerifyMode::Artifacts,
                    command: vec![],
                    cwd: root,
                    expect_exit_code: 0,
                    expect_file: None,
                    expect_digest: None,
                    artifacts: vec![pet_kernel::ArtifactEntry::new(
                        path.to_string_lossy(),
                        Some(digest.clone()),
                    )],
                },
                cancel,
            })
            .await?;
        // The verdict stands on whichever summary carried the fact, but the record has to say
        // what it *did not* stand on: a summary that could not supply the fact appears in the
        // execution path as `execution_gap`, and a pass that silently dropped it reads like
        // the only summary was the complete one. The gap is reported beside the scope note
        // rather than replacing it — this turn still verified an artifact, it just did so
        // while another execution's summary was unusable.
        let reason = match execution_gap.as_deref() {
            Some(gap) if !gap.is_empty() => format!("{} {}", pet_kernel::ARTIFACT_SCOPE_NOTE, gap),
            _ => pet_kernel::ARTIFACT_SCOPE_NOTE.to_string(),
        };
        Ok(
            json!({"passed":outcome.verdict == Verdict::Verified,"status":"artifact_checked","artifactDigest":digest,"reason":reason,"result":outcome.result}),
        )
    }
}

/// What an execution's durable per-file summary says about the one path a criterion names.
enum SummaryFinding {
    /// The summary names this path in `added` or `modified`, states it as the whole
    /// difference it measured, and the digest it recorded is the bytes on disk now.
    Confirmed(String),
    /// The summary cannot supply this criterion's fact, and this sentence says which fact is
    /// missing rather than reading like a rule about `exec.run`.
    Missing(String),
}

/// Reads one `tool_result` payload's `artifacts` block as evidence about `path`.
///
/// The block is the execution's own before/after scan and each entry is what that scan left
/// the file at, so accepting an entry only ever states a positive fact: *this execution
/// attributed this file, with this digest* — never *nothing else changed*. Two consequences
/// follow and neither needs a second scan here:
///
/// * the recorded digest is compared with the bytes on disk now, because "what the execution
///   left" is not "what is there at judgement time" — a later step may have moved them;
/// * a block that states `complete: false` is refused even when it does name the path. Its
///   lists are a prefix cut by entry/byte bounds, so which files are in them depends on where
///   names sort inside those bounds: the verdict would follow the cut rather than the work.
///   The same `complete: false` also makes a *missing* path meaningless evidence, so absence
///   is never read out of a cut block either. Both refusals quote `dropped`, which is how the
///   loss stops being silent.
///
/// `removed` is recorded but is never an artifact — there is no file left whose bytes a check
/// could read — and a scan that refused to read the path states nothing about it.
/// Whether the review that owns this judgement has been stopped.
///
/// The token lives on the review request; a judgement without a review (a plain goal turn) is
/// never "stopped" by this path.
fn stopped(review: Option<&super::review::ReviewRequest>) -> bool {
    review.is_some_and(|request| request.cancel.is_cancelled())
}

fn execution_summary_finding(summary: &Value, root: &Path, path: &Path) -> SummaryFinding {
    if summary.is_null() {
        return SummaryFinding::Missing(
            "the result payload carries no artifacts block at all — this execution recorded no \
             per-file attribution"
                .into(),
        );
    }
    if summary["version"].as_str() != Some(pet_kernel::event::TOOL_ARTIFACTS_VERSION) {
        return SummaryFinding::Missing(format!(
            "the result payload's artifacts block is a version this build does not read \
             ({version}), and half an unknown record is not a fact",
            version = summary["version"]
        ));
    }
    if summary["root"]
        .as_str()
        .and_then(|stated| Path::new(stated).canonicalize().ok())
        .as_deref()
        != Some(root)
    {
        return SummaryFinding::Missing(format!(
            "the block is about a different tree ({root}), so it says nothing about this \
             criterion's workspace",
            root = summary["root"]
        ));
    }
    let named = |list: &str| {
        summary[list].as_array().and_then(|entries| {
            entries.iter().find(|entry| {
                entry["path"]
                    .as_str()
                    .and_then(|stated| Path::new(stated).canonicalize().ok())
                    .as_deref()
                    == Some(path)
            })
        })
    };
    let counts = format!(
        "dropped {{added:{}, modified:{}, removed:{}, refused:{}}}",
        summary["dropped"]["added"],
        summary["dropped"]["modified"],
        summary["dropped"]["removed"],
        summary["dropped"]["refused"],
    );
    let complete = summary["complete"].as_bool() == Some(true);
    if let Some(entry) = named("added").or_else(|| named("modified")) {
        if !complete {
            return SummaryFinding::Missing(format!(
                "the block does name this path, but it is not the whole difference the execution \
                 measured (complete:false, sourceComplete:{}, {counts}), so the file sits in a \
                 prefix cut by the record's bounds rather than in a stated difference",
                summary["sourceComplete"],
            ));
        }
        let recorded = entry["sha256"].as_str().unwrap_or_default();
        return match std::fs::read(path) {
            Ok(bytes) if sha256_digest(&bytes) == recorded => {
                SummaryFinding::Confirmed(recorded.to_string())
            }
            Ok(bytes) => SummaryFinding::Missing(format!(
                "the block records {recorded} for this path, but the bytes on disk now are {}: \
                 the execution's record and the workspace disagree",
                sha256_digest(&bytes)
            )),
            Err(error) => SummaryFinding::Missing(format!(
                "the block names this path but it cannot be read now ({error})"
            )),
        };
    }
    if let Some(entry) = named("removed") {
        return SummaryFinding::Missing(format!(
            "the execution recorded this path as removed ({digest}); a removal is recorded and \
             is never an artifact, because there are no bytes left for a check to read",
            digest = entry["sha256"]
        ));
    }
    if let Some(refusal) = named("refused") {
        return SummaryFinding::Missing(format!(
            "the execution's scan refused to read this path ({reason}), so it measured nothing \
             here",
            reason = refusal["reason"]
        ));
    }
    if !complete {
        return SummaryFinding::Missing(format!(
            "the block is not the whole difference (complete:false, sourceComplete:{}, {counts}), \
             so a path missing from it is no evidence that the execution left it alone",
            summary["sourceComplete"],
        ));
    }
    SummaryFinding::Missing(format!(
        "the execution's before/after scan is the whole difference it measured (complete:true) \
         and lists {added} added, {modified} modified and {removed} removed file(s), this path \
         in none of them",
        added = summary["added"].as_array().map_or(0, Vec::len),
        modified = summary["modified"].as_array().map_or(0, Vec::len),
        removed = summary["removed"].as_array().map_or(0, Vec::len),
    ))
}

/// The workspace's identity for goal evidence.
///
/// This is the walker `fs.search`/`fs.glob` already use: the project's own ignore files
/// plus the hard exclusion table (`.git`, `target`, `node_modules`, …), symlinks never
/// followed, and bounded content hashing so a large repository is not read end to end on
/// every turn. See `pet_tools::workspace_identity` for the bounds and what is hashed.
///
/// The digest alone is what most callers need; a caller that also has to say *how much* of
/// the tree the number covers reads [`GoalService::workspace_state`] instead, which carries
/// `truncated`.
pub fn workspace_digest(root: &Path) -> Result<String, String> {
    pet_tools::workspace_identity::digest(root).map(|digest| digest.digest)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::goals::review::{ReviewRequest, ReviewStop, ReviewedMaterial};
    use crate::goals::{Evidence, GoalBudget, Independence, TurnObservation};
    use pet_kernel::Identity;
    use pet_store::StoreOptions;
    use serde_json::json;
    use std::collections::BTreeMap;
    use std::path::PathBuf;

    struct Setup {
        root: PathBuf,
        workspace: PathBuf,
        service: GoalService,
        identity: Identity,
        digest: String,
    }

    fn setup(label: &str, criteria: Value) -> Setup {
        let root = std::env::temp_dir().join(format!(
            "goal-service-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:svc",
            "instance:svc",
            1,
        ))
        .expect("store");
        let service = GoalService::new(store.clone());
        let acceptance: AcceptanceSpec = serde_json::from_value(json!({
            "mode": "all",
            "judge": "evaluator",
            "criteria": criteria,
        }))
        .expect("acceptance");
        let goal = GoalRecord::create(
            "goal:svc",
            "deliver the report",
            "workspace:svc",
            "config:svc",
            acceptance,
            GoalBudget::default(),
            true,
        )
        .expect("goal");
        service.save(goal, None, "create:svc").expect("saved goal");
        let identity = Identity::new(
            "profile:svc",
            "instance:svc",
            1,
            "backend:local",
            "session:svc",
            "branch:svc",
        )
        .with_turn("turn:svc");
        let digest = service.workspace_state(&workspace).expect("digest").digest;
        Setup {
            root,
            workspace,
            service,
            identity,
            digest,
        }
    }

    fn rubric_criterion() -> Value {
        json!({
            "id": "quality",
            "statement": "the report answers the request",
            "required": true,
            "kind": "rubric",
            "evidence": {
                "rubricRef": "blob:rubric",
                "judgeRef": "judge:test",
                "rubricSha": pet_kernel::canonical::sha256_digest(b"rubric"),
            },
            "independence": "machine",
        })
    }

    fn command(arguments: &str) -> Value {
        let argv = if cfg!(windows) {
            json!(["C:/Windows/System32/cmd.exe", "/D", "/C", arguments])
        } else {
            json!(["/bin/sh", "-c", arguments])
        };
        json!({
            "command": argv,
            "cwd": ".",
            "timeoutMs": 10000,
            "maxOutputBytes": 4096,
            "expectedExit": 0,
        })
    }

    fn check_criterion() -> Value {
        json!({
            "id": "check:ready",
            "statement": "the condition holds",
            "required": true,
            "kind": "check",
            "evidence": command("exit 0"),
            "independence": "machine",
        })
    }

    fn manual_criterion() -> Value {
        json!({
            "id": "sign-off",
            "statement": "the user accepts the report",
            "required": true,
            "kind": "manual",
            "evidence": {},
            "independence": "user_attested",
        })
    }

    fn passing_check() -> BTreeMap<String, Value> {
        BTreeMap::from([(
            "check:ready".to_string(),
            json!({"passed": true, "result": {"verdict": "verified", "verifier": {
                "verifierId": pet_loop::verify::VERIFIER_ID,
                "implementationVersion": pet_loop::verify::VERIFIER_VERSION
            }}, "independence": "separate_process"}),
        )])
    }

    fn review(setup: &Setup, verdict: super::super::evaluator::EvaluatorVerdict) -> ReviewRequest {
        ReviewRequest {
            criterion_revision: 1,
            count_turn: true,
            verdict,
            coverage_judged: true,
            parent_turn_id: "turn:svc".to_string(),
            workspace_digest: setup.digest.clone(),
            subject_digest: setup.digest.clone(),
            progress_materials: Vec::new(),
            progress_rubrics: Vec::new(),
            reviewed_materials: Vec::new(),
            cancel: pet_kernel::CancelToken::new(),
            registration: None,
            stopped: ReviewStop::Cancel,
            reviewer_unavailable: false,
            evaluator_id: "evaluator:svc".to_string(),
            evaluator_evidence_ref: "blob:review".to_string(),
            reason: None,
        }
    }

    fn observation() -> TurnObservation {
        TurnObservation {
            turn_id: "turn:svc".to_string(),
            attempt: 1,
            workspace_digest: String::new(),
            content_digest: String::new(),
            action_digest: "sha256:action".to_string(),
            artifact_digest: "sha256:artifact".to_string(),
            new_facts_digest: "sha256:facts".to_string(),
            work_requests: 0,
            active_ms: 1,
            waiting_user: false,
            blocked: false,
            model_done: true,
            evidence: vec![],
        }
    }

    fn proof(criterion: &str, digest: &str, passed: bool) -> Evidence {
        let proof_source = if criterion == "file" {
            ProofSource::verifier(
                pet_loop::verify::ARTIFACT_VERIFIER_ID,
                pet_loop::verify::ARTIFACT_VERIFIER_VERSION,
            )
        } else {
            ProofSource::verifier(
                pet_loop::verify::VERIFIER_ID,
                pet_loop::verify::VERIFIER_VERSION,
            )
        };
        Evidence {
            criterion_id: criterion.to_string(),
            goal_revision: 1,
            workspace_digest: digest.to_string(),
            attempt: 1,
            evidence_ref: format!("blob:{criterion}"),
            independence: Independence::Machine,
            passed,
            proof_source: Some(proof_source),
        }
    }

    fn row_revision(service: &GoalService) -> u64 {
        service.read("goal:svc").expect("read").expect("goal").0
    }

    /// A stop that lands before the save voids the pass for **every** result the fold could
    /// have produced — including `waiting_review`, where an attestation could otherwise finish
    /// work the user stopped.
    #[tokio::test]
    async fn a_cancelled_review_voids_the_pass_for_every_result() {
        let setup = setup(
            "cancel-all",
            json!([rubric_criterion(), check_criterion(), manual_criterion()]),
        );
        let mut review = review(&setup, super::super::evaluator::EvaluatorVerdict::Pass);
        review.stopped = ReviewStop::Pause;
        review
            .cancel
            .cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        let judged = setup
            .service
            .judge_observation(
                "goal:svc",
                observation(),
                &setup.workspace,
                &setup.identity,
                Some(&setup.digest),
                Some(passing_check()),
                Some(review),
            )
            .await
            .expect("judged");
        assert_eq!(
            judged.status,
            GoalStatus::Paused,
            "the continuation's stop semantics decide the status: {}",
            judged.next_action
        );
        assert!(
            judged.last_review.is_none(),
            "the stopped review's pass is not reusable"
        );
        let quality = judged
            .evidence
            .iter()
            .find(|item| item.criterion_id == "quality")
            .expect("rubric evidence");
        assert!(
            !quality.passed,
            "the review's own criterion cannot stay green after its pass was revoked"
        );

        // Either the click is refused outright (the machine criteria no longer have passing
        // evidence) or it lands and the goal still does not complete (the verdict is missing).
        // Both are "the stop won"; neither may complete stopped work.
        match setup.service.attest_manual(
            "goal:svc",
            row_revision(&setup.service),
            "sign-off",
            &setup.digest,
            1,
            "mutation:attest",
        ) {
            Ok(attested) => assert_ne!(
                attested.status,
                GoalStatus::Completed,
                "attesting cannot complete work the user stopped: {}",
                attested.next_action
            ),
            Err(reason) => assert!(
                reason.contains("no passing evidence") || reason.contains("independent evaluator"),
                "the refusal names the missing proof: {reason}"
            ),
        }
        let _ = std::fs::remove_dir_all(&setup.root);
    }

    /// A check that rewrites a reviewed file under an ignored directory still voids the review:
    /// the workspace walk cannot see it, so the reviewed file set is re-read by path.
    #[tokio::test]
    async fn a_later_check_that_rewrites_reviewed_material_voids_the_review() {
        let setup = setup("rewrite", json!([rubric_criterion(), check_criterion()]));
        std::fs::create_dir_all(setup.workspace.join("target")).expect("target dir");
        let artifact = setup.workspace.join("target").join("report.txt");
        std::fs::write(&artifact, b"the reviewed bytes").expect("artifact");
        let reviewed = pet_kernel::canonical::sha256_digest(b"the reviewed bytes");

        let rewrite = if cfg!(windows) {
            "echo replaced>target\\report.txt"
        } else {
            "echo replaced > target/report.txt"
        };
        let acceptance: AcceptanceSpec = serde_json::from_value(json!({
            "mode": "all",
            "judge": "evaluator",
            "criteria": [rubric_criterion(), {
                "id": "check:ready",
                "statement": "the condition holds",
                "required": true,
                "kind": "check",
                "evidence": command(rewrite),
                "independence": "machine",
            }],
        }))
        .expect("acceptance");
        let goal = GoalRecord::create(
            "goal:svc",
            "deliver the report",
            "workspace:svc",
            "config:svc",
            acceptance,
            GoalBudget::default(),
            true,
        )
        .expect("goal");
        setup
            .service
            .save(goal, Some(row_revision(&setup.service)), "update:rewrite")
            .expect("acceptance saved");

        let mut review = review(&setup, super::super::evaluator::EvaluatorVerdict::Pass);
        review.reviewed_materials = vec![ReviewedMaterial {
            criterion_id: "quality".to_string(),
            path: "target/report.txt".to_string(),
            digest: reviewed,
        }];
        let judged = setup
            .service
            .judge_observation(
                "goal:svc",
                observation(),
                &setup.workspace,
                &setup.identity,
                Some(&setup.digest),
                None,
                Some(review),
            )
            .await
            .expect("judged");
        assert_ne!(
            judged.status,
            GoalStatus::Completed,
            "a deliverable rewritten after its check cannot complete the goal: {}",
            judged.next_action
        );
        assert!(
            judged.last_review.is_none(),
            "the review is void: the bytes it read are gone"
        );
        assert!(
            judged.evidence.iter().all(|item| !item.passed),
            "the turn's evidence is void as well: {:?}",
            judged.evidence
        );
        assert!(
            judged.next_action.contains("reviewed material changed"),
            "the record names what changed: {}",
            judged.next_action
        );
        let _ = std::fs::remove_dir_all(&setup.root);
    }

    /// An attestation after an unreviewed turn cannot borrow the previous turn's pass.
    #[tokio::test]
    async fn an_attestation_cannot_reuse_a_pass_from_an_earlier_turn() {
        let setup = setup(
            "attest-borrow",
            json!([
                {
                    "id": "file",
                    "statement": "the report is on disk",
                    "required": true,
                    "kind": "artifact",
                    "evidence": {"path": "report.txt", "expect": {"exists": true}},
                    "independence": "machine",
                },
                check_criterion(),
                manual_criterion(),
            ]),
        );
        let (_, mut goal) = setup.service.read("goal:svc").expect("read").expect("goal");

        // A: the reviewer said DONE, the check was red.
        let mut first = observation();
        first.evidence = vec![
            proof("file", &setup.digest, true),
            proof("check:ready", &setup.digest, false),
        ];
        goal.fold_observation(
            first,
            true,
            Some(&review(
                &setup,
                super::super::evaluator::EvaluatorVerdict::Pass,
            )),
        )
        .expect("turn a");
        assert!(goal.evaluator_accepted(&setup.workspace, &setup.digest));
        assert_ne!(goal.status, GoalStatus::Completed);

        // B: no review, the check is green.
        let mut second = observation();
        second.turn_id = "turn:svc-b".into();
        second.attempt = 2;
        second.evidence = vec![
            proof("file", &setup.digest, true),
            proof("check:ready", &setup.digest, true),
        ];
        goal.fold_observation(second, true, None).expect("turn b");
        assert!(
            goal.last_review.is_none(),
            "B replaced A's evidence, so A's verdict is retired"
        );
        assert!(!goal.evaluator_accepted(&setup.workspace, &setup.digest));
        assert_ne!(goal.status, GoalStatus::Completed);
        let revision = row_revision(&setup.service);
        setup
            .service
            .save(goal, Some(revision), "update:after-b")
            .expect("saved");

        let attested = setup
            .service
            .attest_manual(
                "goal:svc",
                row_revision(&setup.service),
                "sign-off",
                &setup.digest,
                2,
                "mutation:attest-b",
            )
            .expect("the attestation is accepted as a state change");
        assert_ne!(
            attested.status,
            GoalStatus::Completed,
            "A's pass cannot complete B's work: {}",
            attested.next_action
        );
        let _ = std::fs::remove_dir_all(&setup.root);
    }

    fn goal_pid_running(pid: u32) -> bool {
        #[cfg(windows)]
        {
            let filter = format!("PID eq {pid}");
            let out = std::process::Command::new("tasklist")
                .args(["/FI", filter.as_str(), "/FO", "CSV", "/NH"])
                .output()
                .expect("tasklist runs");
            String::from_utf8_lossy(&out.stdout).contains(&format!("\"{pid}\","))
        }
        #[cfg(unix)]
        {
            std::process::Command::new("kill")
                .args(["-0", &pid.to_string()])
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .status()
                .map(|status| status.success())
                .unwrap_or(false)
        }
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_stopped_review_cancels_a_running_goal_artifact_check() {
        let setup = setup(
            "artifact-check-cancel",
            json!([{
                "id": "file",
                "statement": "the report is on disk",
                "required": true,
                "kind": "artifact",
                "evidence": {"path": "report.txt", "expect": {"exists": true}},
                "independence": "machine",
            }]),
        );
        let artifact_path = setup.workspace.join("report.txt");
        std::fs::write(&artifact_path, b"goal artifact bytes").expect("artifact");
        let write_summary = format!(
            "{}\n",
            pet_kernel::canonical::sha256_digest(b"goal artifact bytes")
        );
        let blob = setup
            .service
            .store
            .put_blob(write_summary.as_bytes())
            .expect("blob stored");
        let path_text = pet_kernel::paths::display_path(&artifact_path);
        let empty_args = setup
            .service
            .store
            .put_blob(b"{}")
            .expect("arguments blob stored");
        setup
            .service
            .store
            .append_events(vec![
                pet_store::NewEvent::new(
                    "event:artifact-call1",
                    pet_kernel::Category::ToolCall,
                    &setup.identity,
                    json!({
                        "operationId": "operation:artifact-write",
                        "toolName": "fs.write",
                        "toolImplementationVersion": "1",
                        "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
                        "argumentsRef": serde_json::to_value(&empty_args).expect("args ref"),
                        "effectClass": "write",
                        "target": {
                            "targetKind": "file",
                            "normalizedTarget": path_text,
                            "versionState": "present",
                            "targetVersion": pet_kernel::canonical::sha256_digest(b"goal artifact bytes"),
                        },
                    }),
                ),
                pet_store::NewEvent::new(
                    "event:artifact-result1",
                    pet_kernel::Category::ToolResult,
                    &setup.identity,
                    json!({
                        "operationId": "operation:artifact-write",
                        "outcome": "succeeded",
                        "pairState": "paired",
                        "outputRef": serde_json::to_value(&blob).expect("blob ref"),
                    }),
                ),
            ])
            .expect("seed artifact write events");

        let marker = setup.root.join("goal-checker-pids.txt");
        let script_path = setup.root.join("goal_checker_sleep.py");
        std::fs::write(
            &script_path,
            "import os, subprocess, sys, time\n\
             child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'])\n\
             with open(sys.argv[1], 'w', encoding='utf-8') as f:\n\
             \x20   f.write(f'{os.getpid()},{child.pid}\\n')\n\
             time.sleep(60)\n",
        )
        .expect("checker script");
        let wrapper = if cfg!(windows) {
            let bat = setup.root.join("goal-checker.bat");
            std::fs::write(
                &bat,
                format!(
                    "@echo off\r\npython -B \"{}\" \"{}\"\r\n",
                    script_path.display(),
                    marker.display()
                ),
            )
            .expect("bat");
            bat
        } else {
            let sh = setup.root.join("goal-checker.sh");
            std::fs::write(
                &sh,
                format!(
                    "#!/bin/sh\npython3 -B '{}' '{}'\n",
                    script_path.display(),
                    marker.display()
                ),
            )
            .expect("sh");
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&sh, std::fs::Permissions::from_mode(0o755))
                    .expect("chmod");
            }
            sh
        };

        let service = GoalService::new(setup.service.store.clone()).with_artifact_verifier(
            pet_loop::ArtifactVerifier::with_exe(&wrapper).with_timeout_ms(8_000),
        );
        let mut review = review(&setup, super::super::evaluator::EvaluatorVerdict::Pass);
        review.stopped = ReviewStop::Pause;
        let review_cancel = review.cancel.clone();
        let stopper_marker = marker.clone();
        let stopper = tokio::spawn(async move {
            for _ in 0..500 {
                if let Ok(text) = std::fs::read_to_string(&stopper_marker) {
                    let parts: Vec<&str> = text.trim().split(',').collect();
                    if parts.len() == 2 {
                        if let (Ok(parent), Ok(child)) =
                            (parts[0].parse::<u32>(), parts[1].parse::<u32>())
                        {
                            review_cancel
                                .cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
                            return (parent, child, tokio::time::Instant::now());
                        }
                    }
                }
                tokio::time::sleep(std::time::Duration::from_millis(20)).await;
            }
            panic!("goal artifact checker never wrote its pid marker");
        });

        let (judged_result, (parent_pid, child_pid, stop_at)) =
            tokio::time::timeout(std::time::Duration::from_secs(20), async {
                let judged = service
                    .judge_observation(
                        "goal:svc",
                        observation(),
                        &setup.workspace,
                        &setup.identity,
                        Some(&setup.digest),
                        None,
                        Some(review),
                    )
                    .await;
                (judged, stopper.await.expect("stopper joins"))
            })
            .await
            .expect("goal judgement returns after stop without waiting out the 8s timeout");

        let elapsed = stop_at.elapsed();
        let judged = judged_result.expect("judged settles");
        assert!(
            elapsed < std::time::Duration::from_secs(3),
            "goal artifact check took {}ms after cancel (limit 3000ms)",
            elapsed.as_millis()
        );
        assert_eq!(
            judged.status,
            GoalStatus::Paused,
            "{:?}",
            judged.next_action
        );
        assert!(judged.evidence.iter().all(|item| !item.passed));
        assert!(
            judged.last_review.is_none()
                && judged.next_action.contains("the continuation was stopped"),
            "the stop branch wins instead of continuing or reusing a review: {}",
            judged.next_action
        );
        assert!(
            !goal_pid_running(parent_pid) && !goal_pid_running(child_pid),
            "checker processes must be gone"
        );
        let _ = std::fs::remove_dir_all(&setup.root);
    }

    fn slow_command_criterion(root: &Path) -> (Value, PathBuf) {
        let marker = root.join("slow-command.marker");
        let script = root.join("slow_command.py");
        std::fs::write(
            &script,
            "import os, sys, time\n\
             with open(sys.argv[1], 'w') as f:\n\
             \x20   f.write(str(os.getpid()))\n\
             time.sleep(60)\n",
        )
        .expect("slow command script");
        let criterion = json!({
            "id": "check:slow",
            "statement": "the slow command check finishes",
            "required": true,
            "kind": "check",
            "evidence": {
                "command": [
                    "python",
                    "-B",
                    pet_kernel::paths::display_path(&script),
                    pet_kernel::paths::display_path(&marker),
                ],
                "cwd": ".",
                "timeoutMs": 15_000,
                "maxOutputBytes": 4096,
                "expectedExit": 0,
            },
            "independence": "machine",
        });
        (criterion, marker)
    }

    async fn run_judgement_with_external_stop(
        setup: &Setup,
        review: ReviewRequest,
        marker: PathBuf,
    ) -> (Result<GoalRecord, String>, u32, std::time::Duration) {
        let token = review.cancel.clone();
        let stopper = tokio::spawn(async move {
            for _ in 0..500 {
                if let Ok(text) = std::fs::read_to_string(&marker) {
                    if let Ok(pid) = text.trim().parse::<u32>() {
                        assert!(
                            goal_pid_running(pid),
                            "slow command pid {pid} must be running before Stop"
                        );
                        token.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
                        return (pid, tokio::time::Instant::now());
                    }
                }
                tokio::time::sleep(std::time::Duration::from_millis(20)).await;
            }
            panic!("slow command criterion never wrote its pid marker");
        });
        let result = setup
            .service
            .judge_observation(
                "goal:svc",
                observation(),
                &setup.workspace,
                &setup.identity,
                Some(&setup.digest),
                None,
                Some(review),
            )
            .await;
        let (pid, stop_at) = stopper.await.expect("stopper joins");
        (result, pid, stop_at.elapsed())
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_command_cancelled_mid_check_settles_cancelled_for_review_stop_cancel() {
        let root = std::env::temp_dir().join(format!(
            "goal-cmd-cancel-probe-{}",
            pet_kernel::time::now_epoch_millis()
        ));
        std::fs::create_dir_all(&root).expect("probe dir");
        let (criterion, marker) = slow_command_criterion(&root);
        let setup = setup("cmd-cancel", json!([criterion]));
        let (revision, goal) = setup.service.read("goal:svc").unwrap().unwrap();
        super::super::runner::record_goal_blocks(
            &setup.service.store,
            &setup.identity,
            &goal,
            revision,
        )
        .expect("blocks recorded");
        let blocks_before = pet_context::LiveBlocks::from_events(
            &setup
                .service
                .store
                .read_all_events(&setup.identity.session_id, &setup.identity.branch_id)
                .unwrap(),
        );
        assert!(!blocks_before.active().is_empty(), "goal blocks are active");

        let mut review = review(&setup, super::super::evaluator::EvaluatorVerdict::Pass);
        review.stopped = ReviewStop::Cancel;
        let (result, pid, elapsed) = run_judgement_with_external_stop(&setup, review, marker).await;

        assert!(
            elapsed < std::time::Duration::from_secs(5),
            "cancel took {}ms",
            elapsed.as_millis()
        );
        let judged = result.expect("a cancelled command check must not escape as Err");
        assert_eq!(judged.status, GoalStatus::Cancelled);
        assert_eq!(judged.last_decision, crate::goals::GoalDecision::Cancelled);
        assert!(judged.last_review.is_none());
        assert!(judged.consumed_turns.contains(&observation().turn_id));
        assert!(judged.evidence.iter().all(|item| !item.passed));
        assert!(!goal_pid_running(pid), "killed command process is reaped");
        let blocks_after = pet_context::LiveBlocks::from_events(
            &setup
                .service
                .store
                .read_all_events(&setup.identity.session_id, &setup.identity.branch_id)
                .unwrap(),
        );
        assert!(
            blocks_after.active().is_empty(),
            "cancelled goal blocks are retired: {:?}",
            blocks_after.active()
        );
        let setup_root = setup.root.clone();
        drop(setup);
        let _ = std::fs::remove_dir_all(&setup_root);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_command_cancelled_mid_check_settles_paused_for_review_stop_pause() {
        let root = std::env::temp_dir().join(format!(
            "goal-cmd-pause-probe-{}",
            pet_kernel::time::now_epoch_millis()
        ));
        std::fs::create_dir_all(&root).expect("probe dir");
        let (criterion, marker) = slow_command_criterion(&root);
        let setup = setup("cmd-pause", json!([criterion]));
        let mut review = review(&setup, super::super::evaluator::EvaluatorVerdict::Pass);
        review.stopped = ReviewStop::Pause;

        let (result, pid, elapsed) = run_judgement_with_external_stop(&setup, review, marker).await;

        assert!(elapsed < std::time::Duration::from_secs(5));
        let judged = result.expect("a paused command check must not escape as Err");
        assert_eq!(judged.status, GoalStatus::Paused);
        assert_eq!(judged.last_decision, crate::goals::GoalDecision::Pause);
        assert!(judged.last_review.is_none());
        assert!(judged.consumed_turns.contains(&observation().turn_id));
        assert!(judged.evidence.iter().all(|item| !item.passed));
        assert!(!goal_pid_running(pid));
        let setup_root = setup.root.clone();
        drop(setup);
        let _ = std::fs::remove_dir_all(&setup_root);
        let _ = std::fs::remove_dir_all(&root);
    }
}
