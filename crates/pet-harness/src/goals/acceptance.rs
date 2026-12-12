use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AcceptanceSpec {
    pub mode: AcceptanceMode,
    pub criteria: Vec<Criterion>,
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
                })
            })
            .map(|criterion| criterion.id.clone())
            .collect()
    }
}
