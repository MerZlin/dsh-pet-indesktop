use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GoalJudge {
    #[default]
    Local,
    Evaluator,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AcceptanceSpec {
    pub mode: AcceptanceMode,
    pub criteria: Vec<Criterion>,
    #[serde(default)]
    pub judge: GoalJudge,
}

#[cfg(test)]
mod judge_tests {
    use super::{AcceptanceSpec, GoalJudge};

    #[test]
    fn old_acceptance_defaults_to_local_and_accepts_evaluator_selector() {
        let old: AcceptanceSpec = serde_json::from_value(serde_json::json!({
            "mode": "all",
            "criteria": []
        }))
        .expect("legacy acceptance remains readable");
        assert_eq!(old.judge, GoalJudge::Local);

        let evaluator: AcceptanceSpec = serde_json::from_value(serde_json::json!({
            "mode": "all",
            "criteria": [],
            "judge": "evaluator"
        }))
        .expect("evaluator selector parses");
        assert_eq!(evaluator.judge, GoalJudge::Evaluator);
    }

    /// The selector is not silent about having nothing to send. A `check` is the engine's own
    /// run and a `manual` criterion is a person's decision, so neither is review material.
    #[test]
    fn an_evaluator_with_nothing_to_send_says_so() {
        let check_only: AcceptanceSpec = serde_json::from_value(serde_json::json!({
            "mode": "all",
            "judge": "evaluator",
            "criteria": [{
                "id": "check:ready",
                "statement": "the workspace is ready",
                "required": true,
                "kind": "check",
                "evidence": {"command": ["checker"], "cwd": ".", "timeoutMs": 1000,
                             "maxOutputBytes": 4096, "expectedExit": 0},
                "independence": "machine"
            }]
        }))
        .expect("acceptance");
        assert!(
            check_only
                .evaluator_note()
                .is_some_and(|note| note.contains("no artifact or rubric material")),
            "an evaluator with no material must say so: {:?}",
            check_only.evaluator_note()
        );

        let with_artifact: AcceptanceSpec = serde_json::from_value(serde_json::json!({
            "mode": "all",
            "judge": "evaluator",
            "criteria": [{
                "id": "file",
                "statement": "the report is on disk",
                "required": true,
                "kind": "artifact",
                "evidence": {"path": "report.txt", "expect": {"exists": true}},
                "independence": "machine"
            }]
        }))
        .expect("acceptance");
        assert!(with_artifact.evaluator_note().is_none());

        let local: AcceptanceSpec = serde_json::from_value(serde_json::json!({
            "mode": "all",
            "judge": "local",
            "criteria": []
        }))
        .expect("acceptance");
        assert!(local.evaluator_note().is_none());
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AcceptanceMode {
    /// The only mode the engine judges and the only one the IPC contract declares.
    ///
    /// The variant stays an enum because the field is a declared `mode` on the wire: adding
    /// a second mode is a contract revision, not a de-serialisation trick.
    All,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Criterion {
    pub id: String,
    pub statement: String,
    pub required: bool,
    pub kind: CriterionKind,
    pub evidence: Value,
    pub independence: Independence,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CriterionKind {
    Check,
    Artifact,
    Rubric,
    Manual,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Independence {
    Machine,
    UserAttested,
}

/// Where a goal criterion's proof came from, when the record says.
///
/// The verification record for a command or artifact check is a
/// `g1-verification-v1` document whose `verifier` block carries `verifierId` and
/// `implementationVersion`. That identity decides whether a stored pass still means what
/// this build's verifier would conclude:
///
/// * **Command verifier (`pet-harness/process-verifier`)**: version 6 moved the child onto
///   the same explicit allow-list `exec.run` uses. A v5 child inherited the process
///   environment (minus credentials), so its exit code is not evidence about what a v6 run
///   under the new environment contract decides. Only the current implementation version
///   is reusable; an older one is re-run.
/// * **Artifact verifier (`pet-harness/artifact-verifier`)**: version 1 and version 2 run the
///   same checker (existence, digest and structural readability); v2 only moved it to the
///   shared environment and recorded a non-sensitive fingerprint. A v1 pass therefore
///   still proves the same artifact fact.
/// * **Independent evaluator**: a rubric verdict is a model judgement, not a verification
///   process with an environment contract, so verifier versions do not apply to it.
///
/// An absent source, an unknown verifier, or a missing version is not assumed compatible:
/// machine evidence with no readable verifier identity is re-run instead of completing the
/// goal. Records written before this field existed can have it recovered from their
/// evidence blob (`GoalService::read`); a non-verification record (a person's attestation)
/// has no source and remains valid.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum ProofSource {
    Verifier {
        #[serde(rename = "verifierId")]
        verifier_id: String,
        #[serde(rename = "implementationVersion")]
        implementation_version: String,
    },
    Evaluator,
}

impl ProofSource {
    pub fn verifier(
        verifier_id: impl Into<String>,
        implementation_version: impl Into<String>,
    ) -> ProofSource {
        ProofSource::Verifier {
            verifier_id: verifier_id.into(),
            implementation_version: implementation_version.into(),
        }
    }

    /// Reads the proof source from the evidence blob this harness stores for a criterion.
    ///
    /// The verifier's `g1-verification-v1` record is nested under `result` (the wrapper
    /// carries `passed`/`status` beside it), and its `verifier` block is the only reliable
    /// place the verifier identity was written in records predating this field. An
    /// independent evaluator's rubric verdict has no process verifier and says so with
    /// `status: "independent_evaluator"`.
    pub fn from_evidence_result(result: &Value) -> Option<ProofSource> {
        let verifier = &result["result"]["verifier"];
        if let (Some(verifier_id), Some(implementation_version)) = (
            verifier["verifierId"].as_str(),
            verifier["implementationVersion"].as_str(),
        ) {
            return Some(ProofSource::verifier(verifier_id, implementation_version));
        }
        (result["status"].as_str() == Some("independent_evaluator"))
            .then_some(ProofSource::Evaluator)
    }
}

/// Artifact verifier versions whose pass establishes the same facts.
///
/// v1 → v2 only moved the checker onto the shared `exec.run` environment contract and added
/// a non-sensitive environment fingerprint; the checker code that reads, hashes and checks
/// the files did not change. A future version that changes what a pass means must not be
/// added here.
const COMPATIBLE_ARTIFACT_VERSIONS: &[&str] = &["1", "2"];

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Evidence {
    pub criterion_id: String,
    pub goal_revision: u64,
    pub workspace_digest: String,
    pub attempt: u64,
    pub evidence_ref: String,
    pub independence: Independence,
    pub passed: bool,
    /// The verifier identity/version that produced a machine proof, when one did; absent on
    /// manual attestations, evaluator verdicts recorded before this field, and legacy
    /// records not yet resolved from their blob.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub proof_source: Option<ProofSource>,
}

impl Evidence {
    /// Whether this proof still supports completion for a criterion of this kind under the
    /// verifier contracts of this build.
    ///
    /// A criterion's independence/revision/digest gate is checked by the caller; this is the
    /// version-compatibility half. Manual evidence is a person's word and has no verifier
    /// contract to match. Machine evidence is accepted only from the known verifiers and
    /// versions whose pass means the same thing; anything unidentified is refused so the
    /// criterion is re-run instead of completing on an old environment contract.
    fn supports_criterion(&self, kind: CriterionKind) -> bool {
        match kind {
            CriterionKind::Manual => true,
            CriterionKind::Check => matches!(
                &self.proof_source,
                Some(ProofSource::Verifier {
                    verifier_id,
                    implementation_version,
                }) if verifier_id.as_str() == pet_loop::verify::VERIFIER_ID
                    && implementation_version.as_str() == pet_loop::verify::VERIFIER_VERSION
            ),
            CriterionKind::Artifact => matches!(
                &self.proof_source,
                Some(ProofSource::Verifier {
                    verifier_id,
                    implementation_version,
                }) if verifier_id.as_str() == pet_loop::verify::ARTIFACT_VERIFIER_ID
                    && COMPATIBLE_ARTIFACT_VERSIONS
                        .contains(&implementation_version.as_str())
            ),
            CriterionKind::Rubric => match &self.proof_source {
                Some(ProofSource::Evaluator) => true,
                Some(ProofSource::Verifier {
                    verifier_id,
                    implementation_version,
                }) => {
                    verifier_id.as_str() == pet_loop::verify::VERIFIER_ID
                        && implementation_version.as_str() == pet_loop::verify::VERIFIER_VERSION
                }
                None => false,
            },
        }
    }
}

impl CriterionKind {
    /// The wire spelling, which is also the spelling the evidence contract knows the kind by.
    pub fn as_str(&self) -> &'static str {
        match self {
            CriterionKind::Check => "check",
            CriterionKind::Artifact => "artifact",
            CriterionKind::Rubric => "rubric",
            CriterionKind::Manual => "manual",
        }
    }
}

impl AcceptanceSpec {
    pub fn validate(&self) -> Result<(), String> {
        let mut ids = std::collections::BTreeSet::new();
        for criterion in &self.criteria {
            if criterion.id.trim().is_empty()
                || criterion.statement.trim().is_empty()
                || !ids.insert(&criterion.id)
            {
                return Err("criteria need unique ids and nonempty statements".into());
            }
            // The evidence shape is one contract for the declaration, this gate and the
            // evaluator; `pet_tools::goal_criteria` owns it, and its refusals are the ones
            // the model reads, so they name the usable shape and the manual fallback.
            pet_tools::goal_criteria::validate_evidence(
                criterion.kind.as_str(),
                &criterion.id,
                &criterion.evidence,
            )?;
            if (criterion.kind == CriterionKind::Manual)
                != (criterion.independence == Independence::UserAttested)
            {
                return Err(format!(
                    "criterion {} has invalid independence",
                    criterion.id
                ));
            }
        }
        Ok(())
    }

    pub fn covered(
        &self,
        evidence: &[Evidence],
        revision: u64,
        digest: &str,
        attempt: u64,
    ) -> bool {
        self.covers(evidence, revision, digest, Some(attempt))
    }

    /// The same judgement without the attempt filter, for the one place a turn is not being
    /// judged: deciding whether to *spend* a turn at all.
    ///
    /// Evidence already bound to this revision and this workspace digest is still proof of the
    /// same facts — the attempt number says which try produced it, not whether it holds. A
    /// process that died between writing the evidence and writing the status would otherwise
    /// buy the same proof a second time on resume. The attempt filter keeps its full force where
    /// it belongs: [`AcceptanceSpec::covered`], the verdict of a finished turn.
    pub fn covered_on_resume(&self, evidence: &[Evidence], revision: u64, digest: &str) -> bool {
        self.covers(evidence, revision, digest, None)
    }

    /// True when at least one criterion is required. Without one there is no verdict that
    /// could ever be "complete".
    pub fn has_required(&self) -> bool {
        self.criteria.iter().any(|criterion| criterion.required)
    }

    /// True when a required criterion is material an independent evaluator can be shown: an
    /// artifact read from disk or a rubric judged against.
    ///
    /// A `check` is executed by the engine and a `manual` criterion is a person's decision, so
    /// neither gives the evaluator anything to read. This is the predicate behind "an
    /// evaluator-judged goal must not complete without the evaluator": a goal with nothing to
    /// send would deadlock if a verdict about nothing were demanded.
    pub fn has_required_reviewable(&self) -> bool {
        self.criteria.iter().any(|criterion| {
            criterion.required
                && matches!(
                    criterion.kind,
                    CriterionKind::Artifact | CriterionKind::Rubric
                )
        })
    }

    /// The one fact a card must state when the host chose the independent evaluator but this
    /// acceptance has nothing to send it: an artifact to read or a rubric to judge against.
    ///
    /// A `check` is executed by the engine and a `manual` criterion is a person's decision, so
    /// with those alone the selector has no effect — completion is decided by the same evidence
    /// a `local` goal uses. Saying so once, here, keeps the engine honest instead of letting the
    /// card display a judge that is never asked.
    pub fn evaluator_note(&self) -> Option<&'static str> {
        (self.judge == GoalJudge::Evaluator && !self.has_required_reviewable()).then_some(
            "judge=evaluator has no artifact or rubric material to send: completion is decided by this acceptance's check/manual evidence",
        )
    }

    /// Refuses an acceptance that could never be satisfied: at least one criterion must be
    /// required. Structural validation stays in [`AcceptanceSpec::validate`] so a goal
    /// already recorded without one still reads back and can be settled, instead of
    /// erroring on every turn.
    pub fn require_effective(&self) -> Result<(), String> {
        if self.has_required() {
            Ok(())
        } else {
            Err(
                "acceptance needs at least one required criterion: without one the goal \
                 has no way to be complete"
                    .into(),
            )
        }
    }

    /// Deterministic criteria (a command check, an artifact) that recorded a failing verdict
    /// at this revision.
    ///
    /// The one implementation of "a red finding", read by [`AcceptanceSpec::covers`] with the
    /// digest of the state that was judged, and by a goal's stop message with `digest: None`
    /// when completion is blocked but no criterion is missing.
    pub fn deterministic_red_ids(
        &self,
        evidence: &[Evidence],
        revision: u64,
        digest: Option<&str>,
        attempt: Option<u64>,
    ) -> Vec<String> {
        self.criteria
            .iter()
            .filter(|criterion| {
                matches!(
                    criterion.kind,
                    CriterionKind::Check | CriterionKind::Artifact
                )
            })
            .filter(|criterion| {
                evidence.iter().any(|item| {
                    item.criterion_id == criterion.id
                        && item.goal_revision == revision
                        && digest.is_none_or(|digest| item.workspace_digest == digest)
                        && attempt.is_none_or(|attempt| item.attempt == attempt)
                        && !item.passed
                })
            })
            .map(|criterion| criterion.id.clone())
            .collect()
    }

    fn covers(
        &self,
        evidence: &[Evidence],
        revision: u64,
        digest: &str,
        attempt: Option<u64>,
    ) -> bool {
        let required: Vec<_> = self
            .criteria
            .iter()
            .filter(|criterion| criterion.required)
            .collect();
        !required.is_empty()
            && self
                .deterministic_red_ids(evidence, revision, Some(digest), attempt)
                .is_empty()
            && required.iter().all(|criterion| {
                // A `manual` criterion is covered by its own kind of proof: a person's
                // attestation, carrying `user_attested` independence. It is never counted as
                // machine-verified, and a machine-independence record can never stand in for
                // it — the predicate below demands the criterion's own independence.
                evidence.iter().any(|item| {
                    item.criterion_id == criterion.id
                        && item.goal_revision == revision
                        && item.workspace_digest == digest
                        && attempt.is_none_or(|attempt| item.attempt == attempt)
                        && !item.evidence_ref.trim().is_empty()
                        && item.passed
                        && item.independence == criterion.independence
                        && item.supports_criterion(criterion.kind)
                })
            })
    }

    /// The required criteria whose covering proof is a person's attestation.
    ///
    /// This is the fact a completion sentence has to carry beside "covered": the goal may be
    /// complete while some of its evidence is `user_attested`, and that is not the same claim
    /// as machine verification.
    pub fn user_attested_ids(&self, evidence: &[Evidence], revision: u64) -> Vec<String> {
        self.criteria
            .iter()
            .filter(|criterion| {
                criterion.required && criterion.independence == Independence::UserAttested
            })
            .filter(|criterion| {
                evidence.iter().any(|item| {
                    item.criterion_id == criterion.id
                        && item.goal_revision == revision
                        && item.passed
                        && item.independence == Independence::UserAttested
                })
            })
            .map(|criterion| criterion.id.clone())
            .collect()
    }

    /// The `required` criteria that still have no passing evidence at this revision.
    ///
    /// This is what a person reads on the card and what the next turn is told to work on; a
    /// goal that only says "not done" leaves the model guessing which sentence it failed.
    /// A criterion is covered exactly when a passing proof carrying **its own** independence
    /// exists at this revision — so a `manual` criterion leaves this list once a person
    /// attested it, and returns if the revision moves (attestations are revision-scoped).
    /// A machine proof from an incompatible verifier implementation is not a pass under the
    /// current contract, so the criterion stays here and the next turn re-runs it.
    pub fn uncovered(&self, evidence: &[Evidence], revision: u64) -> Vec<String> {
        self.criteria
            .iter()
            .filter(|criterion| criterion.required)
            .filter(|criterion| {
                !evidence.iter().any(|item| {
                    item.criterion_id == criterion.id
                        && item.goal_revision == revision
                        && item.passed
                        && item.independence == criterion.independence
                        && item.supports_criterion(criterion.kind)
                })
            })
            .map(|criterion| criterion.id.clone())
            .collect()
    }
}
