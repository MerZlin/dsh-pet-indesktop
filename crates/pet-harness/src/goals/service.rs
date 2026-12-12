use std::path::Path;

use pet_kernel::canonical::{canonicalize, sha256_digest};
use pet_kernel::event::Verdict;
use pet_kernel::ports::{Verifier, VerifyContext, VerifyMode, VerifySpec};
use pet_kernel::Identity;
use pet_store::Store;
use serde_json::{json, Value};

use super::process_judge::ProcessRubricJudge;
use super::{
    AcceptanceSpec, CriterionKind, Evidence, GoalRecord, GoalStatus, Independence, TurnObservation,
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
}

impl GoalService {
    pub fn new(store: Store) -> Self {
        Self {
            store,
            artifact_verifier: pet_loop::ArtifactVerifier::new(),
            judges: std::collections::BTreeMap::new(),
            workspace_file_limit: pet_tools::workspace_identity::FILE_LIMIT,
        }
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
    pub fn materialize_rubric_texts(
        &self,
        acceptance: &mut AcceptanceSpec,
        identity: Option<&Identity>,
        host_backend: Option<&str>,
    ) -> Result<u32, super::RubricTextRefusal> {
        let offers_text = acceptance.criteria.iter().any(|criterion| {
            criterion
                .evidence
                .get(super::rubric_text::RUBRIC_TEXT_FIELD)
                .is_some()
        });
        if !offers_text {
            return Ok(0);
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
        let mut landed = 0;
        for criterion in &mut acceptance.criteria {
            if super::rubric_text::materialize(&self.store, &mut criterion.evidence)?.is_some() {
                landed += 1;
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
        let blob = self
            .store
            .put_blob(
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
            evidence_ref: blob.digest,
            independence: Independence::UserAttested,
            passed: true,
        });
        goal.uncovered = goal.acceptance.uncovered(&goal.evidence, goal.revision);
        // With the manual remainder attested, the goal is judged like any other: every
        // required criterion now has a passing proof of its own kind, so it completes — and
        // the sentence says which proofs were a person's word rather than machine-verified.
        let covered = goal
            .acceptance
            .covered(&goal.evidence, goal.revision, digest, attempt);
        if covered {
            let sentence = goal.covered_sentence();
            goal.status = GoalStatus::Completed;
            goal.last_decision = super::fold::GoalDecision::Complete;
            goal.next_action = sentence;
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
        Ok(goal)
    }

    pub fn read(&self, goal_id: &str) -> Result<Option<(u64, GoalRecord)>, String> {
        self.store
            .goal_read(goal_id)
            .map_err(|error| error.to_string())?
            .map(|row| {
                serde_json::from_value(row.document)
                    .map(|goal| (row.revision, goal))
                    .map_err(|error| error.to_string())
            })
            .transpose()
    }

    /// Every goal record this store holds, newest revision of each.
    pub fn list(&self, limit: u32) -> Result<Vec<(u64, GoalRecord)>, String> {
        self.store
            .goal_list(limit)
            .map_err(|error| error.to_string())?
            .into_iter()
            .map(|row| {
                serde_json::from_value(row.document)
                    .map(|goal| (row.revision, goal))
                    .map_err(|error| error.to_string())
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
                serde_json::from_value(row.document)
                    .map(|goal| (row.revision, goal))
                    .map_err(|error| error.to_string())
            })
            .collect()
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
        let before = match before {
            Some(digest) => digest.to_string(),
            None => self.workspace_state(workspace)?.digest,
        };
        turn.workspace_digest = before.clone();
        for criterion in &goal.acceptance.criteria {
            let verification_id = format!(
                "verification:goal-{}-{}",
                pet_kernel::time::now_epoch_millis(),
                turn.evidence.len()
            );
            let result: Value = match criterion.kind {
                CriterionKind::Check => {
                    match checks.as_ref().and_then(|all| all.get(&criterion.id)) {
                        Some(outcome) => outcome.clone(),
                        None if checks.is_none() => super::check::evidence(
                            &super::check::run(criterion, workspace, identity, verification_id)
                                .await?,
                        ),
                        None => {
                            json!({"passed":false,"reason":"check was not reached in this turn"})
                        }
                    }
                }
                CriterionKind::Artifact => {
                    match self
                        .evaluate_artifact(criterion, workspace, identity, verification_id)
                        .await
                    {
                        Ok(result) => result,
                        Err(reason) => {
                            json!({"passed":false,"status":"artifact_unproven","reason":reason})
                        }
                    }
                }
                CriterionKind::Rubric => {
                    match self
                        .evaluate_rubric(criterion, workspace, identity, verification_id)
                        .await
                    {
                        Ok(result) => result,
                        Err(reason) => {
                            json!({"passed":false,"status":"judge_unavailable","reason":reason})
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
            if result["passed"] != true {
                if let Some(reason) = result["reason"].as_str() {
                    failures.push(format!("{}: {reason}", criterion.id));
                }
            }
            let blob = self
                .store
                .put_blob(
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
                evidence_ref: blob.digest,
                independence: criterion.independence,
                passed: result["passed"] == true,
            });
        }
        let after = self.workspace_state(workspace)?;
        if after.digest != before {
            failures.push("workspace changed during acceptance; all evidence invalidated".into());
            for item in &mut turn.evidence {
                item.passed = false;
            }
        }
        goal.fold_observation(
            turn.clone(),
            review.as_ref().is_none_or(|request| request.count_turn),
            review.is_some(),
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
        self.save(
            goal.clone(),
            Some(revision),
            &format!("goal-observation:{goal_id}:{}", turn.turn_id),
        )?;
        Ok(goal)
    }

    async fn evaluate_rubric(
        &self,
        criterion: &super::Criterion,
        workspace: &Path,
        identity: &Identity,
        verification_id: String,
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
                        Some(digest),
                    )],
                },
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
            json!({"passed":outcome.verdict == Verdict::Verified,"status":"artifact_checked","reason":reason,"result":outcome.result}),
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
