//! Independent evaluation of a goal's reviewed work (Astra kernel plan §3, minimal form).
//!
//! The defect this removes: a goal's completion was judged by the turn that produced the work.
//! `review.rs` re-ran the rubric inside the same harness, against the same evidence context,
//! with the producing model's own turn as the trigger. Unattended, that is the producer grading
//! its own paper.
//!
//! What happens here instead, in order:
//!
//! 1. **The subject, from disk.** The request is built from the goal's own current revision and
//!    acceptance, never from the producing model's words: the authoritative goal objective and
//!    its revision source, the criteria (with the pinned rubric text where a criterion has one),
//!    every declared artifact read from the workspace now, and the current revision's evidence
//!    references. [`EvaluatorRequest`] has no field for an answer or a transcript, so this
//!    module cannot see them.
//! 2. **One isolated request.** One user message, no tools, no history — the same shape
//!    [`crate::review`] uses, and for the same reason: what makes the judge independent is that
//!    the producing context cannot reach it. The request's own facts are recorded
//!    ([`EvaluatorJudgeRecord`]) so the claim is checkable instead of asserted.
//! 3. **A closed, three-valued answer.** `pass`, `fail` or `unknown`, plus a sentence and
//!    optional findings. The whole answer must be one complete JSON object or one complete
//!    code fence holding it; an object quoted in prose is not an answer. An answer that does
//!    not parse, or names a verdict outside the set, is `unknown` — never `pass`. Findings may
//!    classify goal coverage (`required_gap`, `missing_evidence`, `optional_suggestion`,
//!    `out_of_scope`): a confirmed required gap maps to `fail`, missing required evidence maps
//!    to `unknown`, while optional and out-of-scope advice never blocks a pass. Coverage is
//!    parsed apart from display fields: a recognized blocking coverage survives a missing or
//!    empty message, while an unreadable coverage makes the answer unparsable and `unknown`. A
//!    `pass` or `fail` that rests on a required artifact, rubric or evidence reference the
//!    evaluator could not read in full (missing, clipped at a bound) is downgraded to `unknown`
//!    by [`unproven_criteria`]: a model's sentence cannot turn a prefix into a statement about
//!    the whole deliverable.
//! 4. **A durable verdict bound to its subject.** The full record goes to the store by content
//!    address; one `branch` lane record (`kind: evaluator_verdict`) names the evaluator, the
//!    goal, the judged revision, the subject digest and that reference. `subjectDigest` is
//!    computed from exactly the bytes step 1 read — never from a second measurement of the
//!    tree — and the verdict, its record and its event all take that one value. A verdict is
//!    about `(goalId, goalRevision, subjectDigest)`: [`read_verdict`] only answers for that
//!    exact subject, and [`EvaluatorRecord::accepts`] refuses anything else. A goal that
//!    moved, or material that changed while the answer was being produced, is a new question —
//!    the old answer does not vouch for it.
//!
//! What this is not: a turn. It holds no tool, advances nothing, and writes no goal state. The
//! one decision it makes is stated where it is used ([`super::service`]): for a reviewed goal,
//! this verdict **is** the rubric criteria's judgement, replacing the in-harness re-check.
//! Deterministic criteria (a command check, an artifact) keep their own independent verifiers —
//! they were never judged by the producing model, so there is nothing here to replace.

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::Category;
use pet_kernel::ports::Provider;
use pet_kernel::{CancelToken, Identity};
use pet_store::{NewEvent, Store};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::path::Path;

use super::{Criterion, CriterionKind, GoalRecord};

/// The version written into every evaluation record. A reader that meets a higher number is
/// meeting a shape it does not know, and that is a fact about the record, not a defect.
pub const EVALUATOR_RECORD_VERSION: &str = "pet-evaluator-verdict-v1";

/// The `kind` of the branch lane record a verdict is filed under.
pub const EVALUATOR_EVENT_KIND: &str = "evaluator_verdict";

/// Why a verdict is `unknown` although no model answer decided it. Spelled here once so the
/// record, the caller and the tests cannot drift apart.
pub const UNKNOWN_NO_MACHINE_CRITERIA: &str =
    "no required machine-checkable criterion: a person decides this goal, not the evaluator";
pub const UNKNOWN_NO_SUBJECT: &str =
    "nothing to judge: no artifact, rubric or evidence reference was part of this request";
pub const UNKNOWN_CANCELLED: &str =
    "the evaluation was cancelled before the evaluator was asked; no judgement happened";
pub const UNKNOWN_UNAVAILABLE: &str = "the evaluator request failed; no judgement happened";
pub const UNKNOWN_UNPROVEN: &str =
    "the answer rested on incomplete material: a required artifact, rubric or evidence reference \
     was not completely readable";
pub const UNKNOWN_SUPERSEDED: &str =
    "the material changed while the evaluation ran; the snapshot this answer judged is void";

/// The three answers an evaluation may carry. Closed set: a fourth verdict is a contract
/// change, and `unknown` is a real answer rather than a softened `pass`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EvaluatorVerdict {
    /// The material proves every criterion the evaluator could inspect.
    Pass,
    /// The material contradicts a criterion.
    Fail,
    /// The material does not let the evaluator decide. Never read as a pass.
    Unknown,
}

impl EvaluatorVerdict {
    pub fn as_str(self) -> &'static str {
        match self {
            EvaluatorVerdict::Pass => "pass",
            EvaluatorVerdict::Fail => "fail",
            EvaluatorVerdict::Unknown => "unknown",
        }
    }

    pub fn is_pass(self) -> bool {
        self == EvaluatorVerdict::Pass
    }

    fn parse(text: &str) -> Option<EvaluatorVerdict> {
        match text.trim().to_ascii_lowercase().as_str() {
            "pass" => Some(EvaluatorVerdict::Pass),
            "fail" => Some(EvaluatorVerdict::Fail),
            "unknown" => Some(EvaluatorVerdict::Unknown),
            _ => None,
        }
    }
}

/// Whether the evaluator's answer was understood.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EvaluatorParse {
    /// The whole answer was one complete JSON object (or one complete code fence holding it) in
    /// the closed shape.
    Parsed,
    /// The answer was not that shape; the verdict is `unknown` and the raw text is kept.
    Unparsable,
    /// No model call was made: there was nothing to judge, the call failed, or it was cancelled.
    NotAttempted,
}

/// What kind of goal-coverage point a finding makes. Optional on the wire so a record written
/// before coverage existed still reads and an older reader ignores the field.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EvaluatorCoverage {
    /// A required requirement in the goal objective has no criterion or is not covered.
    RequiredGap,
    /// A required criterion or requirement is verifiable but the material does not prove it.
    MissingEvidence,
    /// A non-required improvement; it never blocks a pass.
    OptionalSuggestion,
    /// A concern beyond the goal objective or criteria; it never blocks a pass.
    OutOfScope,
}

impl EvaluatorCoverage {
    pub fn as_str(self) -> &'static str {
        match self {
            EvaluatorCoverage::RequiredGap => "required_gap",
            EvaluatorCoverage::MissingEvidence => "missing_evidence",
            EvaluatorCoverage::OptionalSuggestion => "optional_suggestion",
            EvaluatorCoverage::OutOfScope => "out_of_scope",
        }
    }

    fn parse(text: &str) -> Option<EvaluatorCoverage> {
        let normalized = text.trim().to_ascii_lowercase().replace('-', "_");
        match normalized.as_str() {
            "required_gap" => Some(EvaluatorCoverage::RequiredGap),
            "missing_evidence" => Some(EvaluatorCoverage::MissingEvidence),
            "optional_suggestion" => Some(EvaluatorCoverage::OptionalSuggestion),
            "out_of_scope" => Some(EvaluatorCoverage::OutOfScope),
            _ => None,
        }
    }
}

/// One point the evaluator makes about one criterion or about the goal objective. Advice a
/// reader acts on, not a verdict of its own. `message` is display text only: a recognized
/// blocking `coverage` decides the verdict guard and is never dropped because `message` or
/// `criterion_id` is missing or empty.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EvaluatorFinding {
    pub criterion_id: String,
    pub message: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub coverage: Option<EvaluatorCoverage>,
}

/// What the judge was, and what its request was allowed to contain.
///
/// Filed with every record because "independent context" is a claim about the request, and a
/// claim a reader cannot check is only a comment. `tools_offered == 0`,
/// `message_count <= 1` and `conversation_context == false` are the three facts that make it
/// true.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EvaluatorJudgeRecord {
    pub provider_id: String,
    pub model_id: String,
    pub tools_offered: u64,
    pub message_count: u64,
    pub conversation_context: bool,
    pub max_tokens: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub deadline_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub idle_ms: Option<u64>,
}

/// What the evaluator was shown, with the digest that makes it checkable.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EvaluatorMaterialRecord {
    /// `sha256` of the rendered goal/criteria/rubrics/artifacts/evidence sections exactly as sent.
    pub digest: String,
    pub bytes: u64,
    /// True when the rendered material was cut at the review material bound: the judge did not
    /// see everything, and that is stated rather than implied.
    pub truncated: bool,
    /// The artifact paths the material covers.
    pub artifacts: Vec<String>,
    /// The criterion ids whose evidence references were included.
    pub evidence: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
}

/// One artifact read from the workspace. `digest` is `None` when the file could not be read —
/// a fact both the guard and the judge see, not an omission.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EvaluatorArtifact {
    pub criterion_id: String,
    pub path: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub digest: Option<String>,
    pub bytes: u64,
    /// The bytes shown to the judge: clipped at the review file bound and, when earlier
    /// material used the budget, at what was left of it. `truncated` says either happened.
    pub content: String,
    pub truncated: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
}

/// The pinned rubric text a rubric criterion declares, read from the goal's own reference.
///
/// `verified` is false when the bytes do not hash to the criterion's `rubricSha`: the text is
/// still shown, but the criterion cannot be proven by it. `truncated` is true when the
/// material budget cut the text: what the judge saw is a prefix, so the criterion cannot be
/// proven by it either.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EvaluatorRubric {
    pub criterion_id: String,
    pub text: String,
    pub verified: bool,
    #[serde(default)]
    pub truncated: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
}

/// One evidence reference the goal already holds, with the bytes it names.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EvaluatorEvidenceRef {
    pub criterion_id: String,
    pub goal_revision: u64,
    pub attempt: u64,
    pub independence: super::Independence,
    pub passed: bool,
    pub evidence_ref: String,
    /// The reference's content as the judge sees it, clipped. `None` when it could not be read.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub content: Option<String>,
    /// True when the material budget cut this reference's text: the judge saw a prefix.
    #[serde(default)]
    pub truncated: bool,
}

/// Where the current goal revision's authoritative text came from.
///
/// The goal record already carries this provenance; the evaluator request reuses it instead of
/// inventing a second goal state. Only the current revision's fields enter here.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EvaluatorGoalSource {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub created_by: Option<super::fold::GoalCreator>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub basis_event_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub basis_event_digest: Option<String>,
}

/// Everything the evaluation is about. Deliberately no answer, no transcript, no turn history:
/// there is no field here that could carry the producing context into the judge.
#[derive(Clone, Debug)]
pub struct EvaluatorRequest {
    pub goal_id: String,
    pub goal_revision: u64,
    /// The current effective goal text — the authoritative requirement the criteria must cover.
    pub goal_objective: String,
    /// The source reference for that revision, from the goal record itself.
    pub goal_source: EvaluatorGoalSource,
    pub parent_turn_id: String,
    /// The digest of exactly the bytes this request reads: artifact content hashes, rubric
    /// bytes hashes and evidence reference digests, hashed together while they are read.
    /// Every later use — the verdict, its record, its event id — takes this value, never a
    /// second reading of the tree.
    pub subject_digest: String,
    pub criteria: Vec<Criterion>,
    pub rubrics: Vec<EvaluatorRubric>,
    pub artifacts: Vec<EvaluatorArtifact>,
    pub evidence: Vec<EvaluatorEvidenceRef>,
    /// True when building the request cut material at the review material bound. Stated in
    /// the record, because a `pass` over a cut-off deliverable is not a pass over the whole.
    pub material_truncated: bool,
}

/// The durable answer: what was judged, by what, and what it decided.
///
/// No wall clock anywhere in here: two evaluations of the same subject with the same answer
/// produce the same record, and therefore the same content address.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EvaluatorRecord {
    pub schema_version: String,
    pub evaluator_id: String,
    pub goal_id: String,
    pub goal_revision: u64,
    pub parent_turn_id: String,
    pub subject_digest: String,
    pub verdict: EvaluatorVerdict,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    pub findings: Vec<EvaluatorFinding>,
    pub parse: EvaluatorParse,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub parse_reason: Option<String>,
    pub material: EvaluatorMaterialRecord,
    pub judge: EvaluatorJudgeRecord,
    /// The evaluator's answer, verbatim — including when it did not parse.
    pub raw: String,
}

impl EvaluatorRecord {
    /// True when this verdict is about exactly this subject. The one place the binding is
    /// decided, so "revision 3's answer" can never be read as "revision 4's".
    pub fn accepts(&self, goal_revision: u64, subject_digest: &str) -> bool {
        self.goal_revision == goal_revision && self.subject_digest == subject_digest
    }
}

/// What the caller gets: the record, its content address, and the event that names it.
#[derive(Clone, Debug, PartialEq)]
pub struct EvaluatorOutcome {
    pub record: EvaluatorRecord,
    /// `blob:<sha256>` — the same spelling verification evidence uses.
    pub evidence_ref: String,
    pub evidence_digest: String,
    pub event_id: String,
    /// True when an existing verdict for this exact subject was read back instead of asking
    /// again. The same subject is judged once.
    pub reused: bool,
}

/// Why no verdict could be made durable. A provider failure is not this: it becomes an
/// `unknown` verdict, because "the evaluator could not answer" is a fact worth recording.
#[derive(Debug)]
pub enum EvaluatorError {
    Store(String),
}

impl std::fmt::Display for EvaluatorError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            EvaluatorError::Store(detail) => write!(formatter, "evaluator store: {detail}"),
        }
    }
}

impl std::error::Error for EvaluatorError {}

// ---------------------------------------------------------------------------
// Building the request
// ---------------------------------------------------------------------------

/// Reads the subject once and names it with the digest of those reads.
///
/// The snapshot and its digest are taken together: the digest is computed from the full
/// bytes that were read here (never from the clipped text the judge sees, which depends on
/// how much room earlier material left), and the request carries it from then on. A later
/// reading of the workspace cannot change which content this request judged.
///
/// Blocking reads, like the goal service's own workspace walk: the caller runs inside the
/// turn's async task and the files are the deliverables it is already touching.
pub fn request_for(
    store: &Store,
    goal: &GoalRecord,
    parent_turn_id: &str,
    workspace: &Path,
) -> EvaluatorRequest {
    enum MaterialTarget {
        Rubric(usize),
        Artifact(usize),
        Evidence(usize),
    }

    let mut budget = crate::review::REVIEW_MATERIAL_MAX_BYTES;
    let mut rubrics: Vec<EvaluatorRubric> = Vec::new();
    let mut artifacts: Vec<EvaluatorArtifact> = Vec::new();
    let mut evidence: Vec<EvaluatorEvidenceRef> = Vec::new();
    let mut truncated = false;
    let mut rubric_facts = Vec::new();
    let mut artifact_facts = Vec::new();
    let mut evidence_facts = Vec::new();
    // Prepared in declaration order so the request, its facts and its digest keep stable order;
    // only budget allocation is sorted: required material first, optional material after.
    let mut allocations: Vec<(bool, usize, MaterialTarget)> = Vec::new();
    let mut sequence = 0usize;
    for criterion in &goal.acceptance.criteria {
        match criterion.kind {
            CriterionKind::Rubric => {
                let (rubric, digest) = rubric_entry(store, criterion);
                rubric_facts.push(json!({
                    "criterionId": rubric.criterion_id,
                    "digest": digest,
                    "verified": rubric.verified,
                }));
                let index = rubrics.len();
                rubrics.push(rubric);
                allocations.push((criterion.required, sequence, MaterialTarget::Rubric(index)));
                sequence += 1;
            }
            CriterionKind::Artifact => {
                let Some(path) = criterion.evidence["path"].as_str() else {
                    continue;
                };
                let artifact = artifact_entry(criterion, path, workspace);
                artifact_facts.push(json!({
                    "criterionId": artifact.criterion_id,
                    "path": artifact.path,
                    "digest": artifact.digest,
                    "bytes": artifact.bytes,
                }));
                let index = artifacts.len();
                artifacts.push(artifact);
                allocations.push((
                    criterion.required,
                    sequence,
                    MaterialTarget::Artifact(index),
                ));
                sequence += 1;
            }
            _ => {}
        }
    }

    for item in goal
        .evidence
        .iter()
        .filter(|item| item.goal_revision == goal.revision)
    {
        let content = match read_blob(store, &item.evidence_ref) {
            Ok(bytes) => {
                evidence_facts.push(json!({
                    "criterionId": item.criterion_id,
                    "evidenceRef": item.evidence_ref,
                    "digest": sha256_digest(&bytes),
                }));
                Some(render_evidence(&bytes))
            }
            Err(_) => {
                evidence_facts.push(json!({
                    "criterionId": item.criterion_id,
                    "evidenceRef": item.evidence_ref,
                    "digest": null,
                }));
                None
            }
        };
        let required = goal
            .acceptance
            .criteria
            .iter()
            .find(|criterion| criterion.id == item.criterion_id)
            .map(|criterion| criterion.required)
            .unwrap_or(true);
        let has_content = content.is_some();
        let index = evidence.len();
        evidence.push(EvaluatorEvidenceRef {
            criterion_id: item.criterion_id.clone(),
            goal_revision: item.goal_revision,
            attempt: item.attempt,
            independence: item.independence,
            passed: item.passed,
            evidence_ref: item.evidence_ref.clone(),
            content,
            truncated: false,
        });
        if has_content {
            allocations.push((required, sequence, MaterialTarget::Evidence(index)));
            sequence += 1;
        }
    }

    allocations.sort_by_key(|(required, order, _)| (!*required, *order));
    for (_, _, target) in allocations {
        match target {
            MaterialTarget::Rubric(index) => {
                let rubric = &mut rubrics[index];
                if rubric.text.len() > budget {
                    let (text, _) = clip_text(&rubric.text, budget);
                    rubric.text = text;
                    rubric.truncated = true;
                    rubric.note = Some(match rubric.note.take() {
                        Some(note) => {
                            format!("{note}; the rubric text was cut at the material bound")
                        }
                        None => "the rubric text was cut at the material bound".to_string(),
                    });
                    truncated = true;
                }
                budget = budget.saturating_sub(rubric.text.len());
            }
            MaterialTarget::Artifact(index) => {
                let artifact = &mut artifacts[index];
                if artifact.content.len() > budget {
                    let (content, _) = clip_text(&artifact.content, budget);
                    artifact.content = content;
                    artifact.truncated = true;
                    truncated = true;
                }
                budget = budget.saturating_sub(artifact.content.len());
            }
            MaterialTarget::Evidence(index) => {
                let item = &mut evidence[index];
                if let Some(text) = item.content.take() {
                    if text.len() > budget {
                        let (clipped, _) = clip_text(&text, budget);
                        item.content = Some(clipped);
                        item.truncated = true;
                        truncated = true;
                    } else {
                        item.content = Some(text);
                    }
                    budget = budget.saturating_sub(item.content.as_ref().map_or(0, String::len));
                }
            }
        }
    }

    let goal_source = goal_source(store, goal);
    let subject_digest = snapshot_digest(
        goal,
        &goal_source,
        &rubric_facts,
        &artifact_facts,
        &evidence_facts,
    );
    EvaluatorRequest {
        goal_id: goal.goal_id.clone(),
        goal_revision: goal.revision,
        goal_objective: goal.objective.clone(),
        goal_source,
        parent_turn_id: parent_turn_id.to_string(),
        subject_digest,
        criteria: goal.acceptance.criteria.clone(),
        rubrics,
        artifacts,
        evidence,
        material_truncated: truncated,
    }
}

/// The current revision's source reference, read from the goal record and, when it names a
/// stored user-intent event, bound to that event's digest without copying the conversation.
fn goal_source(store: &Store, goal: &GoalRecord) -> EvaluatorGoalSource {
    let basis_event_digest = goal.basis_event_id.as_deref().and_then(|event_id| {
        let event = store.event_by_id(event_id).ok().flatten()?;
        let payload = json!({
            "eventId": event.event_id,
            "identity": {
                "sessionId": event.identity.session_id,
                "branchId": event.identity.branch_id,
                "turnId": event.identity.turn_id,
            },
            "payload": event.payload,
        });
        let canonical = pet_kernel::canonical::canonicalize(&payload)
            .unwrap_or_else(|_| serde_json::to_string(&payload).expect("the event serializes"));
        Some(sha256_digest(canonical.as_bytes()))
    });
    EvaluatorGoalSource {
        created_by: goal.created_by,
        basis_event_id: goal.basis_event_id.clone(),
        basis_event_digest,
    }
}

/// `sha256` over the facts of one read, taken while those bytes were read.
///
/// Content-address style: only full-byte digests participate, never the clipped text or a
/// note, so two evaluations that read the same files name the same subject even when the
/// material budget placed the cut in a different spot. The goal objective and its revision
/// source are part of the subject: the same files under a different goal are a different
/// question, and earlier goal revisions never enter here.
fn snapshot_digest(
    goal: &GoalRecord,
    goal_source: &EvaluatorGoalSource,
    rubrics: &[Value],
    artifacts: &[Value],
    evidence: &[Value],
) -> String {
    let document = json!({
        "version": 2,
        "goalId": goal.goal_id,
        "goalRevision": goal.revision,
        "goalObjective": goal.objective,
        "goalSource": goal_source,
        "rubrics": rubrics,
        "artifacts": artifacts,
        "evidence": evidence,
    });
    let canonical = pet_kernel::canonical::canonicalize(&document)
        .unwrap_or_else(|_| serde_json::to_string(&document).expect("the snapshot serializes"));
    sha256_digest(canonical.as_bytes())
}

/// Cuts `text` to at most `budget` bytes without splitting a character.
fn clip_text(text: &str, budget: usize) -> (String, bool) {
    if text.len() <= budget {
        return (text.to_string(), false);
    }
    let mut end = budget.min(text.len());
    while end > 0 && !text.is_char_boundary(end) {
        end -= 1;
    }
    (text[..end].to_string(), true)
}

fn rubric_entry(store: &Store, criterion: &Criterion) -> (EvaluatorRubric, Option<String>) {
    let reference = criterion.evidence["rubricRef"]
        .as_str()
        .unwrap_or_default()
        .to_string();
    let expected = criterion.evidence["rubricSha"]
        .as_str()
        .unwrap_or_default()
        .to_string();
    let mut rubric = EvaluatorRubric {
        criterion_id: criterion.id.clone(),
        text: String::new(),
        verified: false,
        truncated: false,
        note: None,
    };
    let bytes = match read_blob(store, &reference) {
        Ok(bytes) => bytes,
        Err(error) => {
            rubric.note = Some(format!("the rubric text cannot be read: {error}"));
            return (rubric, None);
        }
    };
    let observed = sha256_digest(&bytes);
    rubric.text = String::from_utf8_lossy(&bytes).into_owned();
    rubric.verified = observed == expected;
    if !rubric.verified {
        rubric.note = Some(format!(
            "the rubric bytes hash to {observed}, not the pinned {expected}"
        ));
    }
    (rubric, Some(observed))
}

/// Resolves one declared artifact path inside the workspace, refusing anything that escapes.
fn resolve_artifact(workspace: &Path, path: &str) -> Result<std::path::PathBuf, String> {
    let root = workspace
        .canonicalize()
        .map_err(|_| "the workspace cannot be read".to_string())?;
    let resolved = root
        .join(path)
        .canonicalize()
        .map_err(|_| "the artifact does not exist".to_string())?;
    if !resolved.starts_with(&root) {
        return Err("the path resolves outside this workspace".into());
    }
    Ok(resolved)
}

fn artifact_entry(criterion: &Criterion, path: &str, workspace: &Path) -> EvaluatorArtifact {
    let mut entry = EvaluatorArtifact {
        criterion_id: criterion.id.clone(),
        path: path.to_string(),
        digest: None,
        bytes: 0,
        content: String::new(),
        truncated: false,
        note: None,
    };
    let resolved = match resolve_artifact(workspace, path) {
        Ok(resolved) => resolved,
        Err(note) => {
            entry.note = Some(note);
            return entry;
        }
    };
    let bytes = match std::fs::read(&resolved) {
        Ok(bytes) => bytes,
        Err(error) => {
            entry.note = Some(format!("the artifact cannot be read: {error}"));
            return entry;
        }
    };
    entry.digest = Some(sha256_digest(&bytes));
    entry.bytes = bytes.len() as u64;
    let limit = crate::review::REVIEW_FILE_MAX_BYTES as usize;
    let (content, cut) = clip_text(&String::from_utf8_lossy(&bytes), limit);
    entry.truncated = cut;
    entry.content = content;
    entry
}

fn read_blob(store: &Store, reference: &str) -> Result<Vec<u8>, String> {
    let digest = reference.strip_prefix("blob:").unwrap_or(reference);
    store.get_blob(digest).map_err(|error| error.to_string())
}

fn render_evidence(bytes: &[u8]) -> String {
    match serde_json::from_slice::<Value>(bytes) {
        Ok(value) => serde_json::to_string_pretty(&value).unwrap_or_else(|_| String::new()),
        Err(_) => String::from_utf8_lossy(bytes).into_owned(),
    }
}

// ---------------------------------------------------------------------------
// The evaluation
// ---------------------------------------------------------------------------

/// Judges one subject and files the verdict. The same subject is judged once: a second call
/// reads the recorded verdict back instead of spending another request.
///
/// A provider failure, a cancellation, "nothing to judge", a required deliverable the
/// evaluator could not read in full, and a deliverable that changed while the model was
/// answering all become an `unknown` verdict with the reason stated — the closure this module
/// owes its caller is a durable answer, never a silent green light.
pub async fn evaluate(
    provider: &dyn Provider,
    store: &Store,
    identity: &Identity,
    request: &EvaluatorRequest,
    workspace: &Path,
    cancel: CancelToken,
) -> Result<EvaluatorOutcome, EvaluatorError> {
    evaluate_with_budget(
        provider,
        store,
        identity,
        request,
        workspace,
        cancel,
        &crate::review::ReviewBudget::default(),
    )
    .await
}

/// [`evaluate`] with an explicit shared review budget.
pub async fn evaluate_with_budget(
    provider: &dyn Provider,
    store: &Store,
    identity: &Identity,
    request: &EvaluatorRequest,
    workspace: &Path,
    cancel: CancelToken,
    budget: &crate::review::ReviewBudget,
) -> Result<EvaluatorOutcome, EvaluatorError> {
    let max_tokens = crate::review::output_budget(provider, budget.max_output_tokens);
    if let Some(existing) = read_verdict(
        store,
        &request.goal_id,
        request.goal_revision,
        &request.subject_digest,
    )? {
        return Ok(existing);
    }

    let material = render_material(request);

    let mut attempt = if no_machine_criteria(request) {
        Attempt::unattempted(UNKNOWN_NO_MACHINE_CRITERIA)
    } else if request.artifacts.is_empty()
        && request.evidence.is_empty()
        && request.rubrics.is_empty()
    {
        Attempt::unattempted(UNKNOWN_NO_SUBJECT)
    } else if cancel.is_cancelled() {
        Attempt::unattempted(UNKNOWN_CANCELLED)
    } else {
        let prompt = format!(
            "{INSTRUCTION}

{}",
            material.text
        );
        match call(
            provider,
            request_id(&request.goal_id, request.goal_revision),
            &prompt,
            max_tokens,
            budget,
            cancel,
        )
        .await
        {
            Ok(raw) => Attempt::answered(raw),
            Err(error) => Attempt::unattempted(&format!("{UNKNOWN_UNAVAILABLE}: {error}")),
        }
    };

    // A verdict is a claim about the snapshot the request carries. Two facts void that
    // claim, and both are decided here once instead of at every caller:
    //
    // * a required artifact, rubric or evidence reference was not readable in full — the
    //   answer rested on a prefix, so neither `pass` nor `fail` is a statement about the
    //   deliverable;
    // * a declared artifact changed while the model was answering — the bytes the request
    //   recorded no longer exist, so this answer is about a superseded version. The record
    //   keeps the old snapshot digest and says the verdict is void; a later evaluation of the
    //   new content names a different subject and cannot reuse this one.
    if attempt.verdict != EvaluatorVerdict::Unknown {
        let superseded = changed_artifacts(request, workspace);
        let unproven = unproven_criteria(request);
        let mut reasons = Vec::new();
        if !superseded.is_empty() {
            reasons.push(format!("{UNKNOWN_SUPERSEDED}: {}", superseded.join(", ")));
        }
        if !unproven.is_empty() {
            reasons.push(format!("{UNKNOWN_UNPROVEN}: {}", unproven.join(", ")));
        }
        if !reasons.is_empty() {
            attempt.verdict = EvaluatorVerdict::Unknown;
            attempt.reason = Some(reasons.join("; "));
        }
    }

    let record = EvaluatorRecord {
        schema_version: EVALUATOR_RECORD_VERSION.to_string(),
        evaluator_id: evaluator_id(identity, &request.goal_id, request.goal_revision),
        goal_id: request.goal_id.clone(),
        goal_revision: request.goal_revision,
        parent_turn_id: request.parent_turn_id.clone(),
        subject_digest: request.subject_digest.clone(),
        verdict: attempt.verdict,
        reason: attempt.reason,
        findings: attempt.findings,
        parse: attempt.parse,
        parse_reason: attempt.parse_reason,
        material: material.record,
        judge: EvaluatorJudgeRecord {
            provider_id: provider.provider_id().to_string(),
            model_id: provider.default_model_id().to_string(),
            tools_offered: 0,
            message_count: attempt.messages,
            conversation_context: false,
            max_tokens,
            deadline_ms: budget.deadline_ms,
            idle_ms: budget.idle_ms,
        },
        raw: attempt.raw,
    };
    publish(store, identity, record)
}

/// Reads the verdict this store recorded for exactly this subject, if any.
///
/// The event id is derived from `(goal, revision, subjectDigest)`, and the record is checked
/// against the same three facts after it is read: an older verdict cannot be handed out for a
/// newer revision, and a verdict about a snapshot that has since changed is not this
/// snapshot's answer.
pub fn read_verdict(
    store: &Store,
    goal_id: &str,
    goal_revision: u64,
    subject_digest: &str,
) -> Result<Option<EvaluatorOutcome>, EvaluatorError> {
    let event_id = verdict_event_id(goal_id, goal_revision, subject_digest);
    let Some(event) = store
        .event_by_id(&event_id)
        .map_err(|error| EvaluatorError::Store(error.to_string()))?
    else {
        return Ok(None);
    };
    if event.payload["kind"].as_str() != Some(EVALUATOR_EVENT_KIND)
        || event.payload["verdict"].as_str().is_none()
        || event.payload["goalRevision"].as_u64() != Some(goal_revision)
        || event.payload["subjectDigest"].as_str() != Some(subject_digest)
    {
        return Ok(None);
    }
    let digest = event.payload["evidenceDigest"]
        .as_str()
        .ok_or_else(|| EvaluatorError::Store("the verdict names no evidence digest".into()))?;
    let bytes = store
        .get_blob(digest)
        .map_err(|error| EvaluatorError::Store(error.to_string()))?;
    if sha256_digest(&bytes) != digest {
        return Err(EvaluatorError::Store(format!(
            "the verdict's bytes do not hash to {digest}"
        )));
    }
    let record: EvaluatorRecord = serde_json::from_slice(&bytes).map_err(|error| {
        EvaluatorError::Store(format!("the verdict record cannot be read: {error}"))
    })?;
    if !record.accepts(goal_revision, subject_digest) {
        return Ok(None);
    }
    Ok(Some(EvaluatorOutcome {
        record,
        evidence_ref: format!("blob:{digest}"),
        evidence_digest: digest.to_string(),
        event_id,
        reused: true,
    }))
}

fn publish(
    store: &Store,
    identity: &Identity,
    record: EvaluatorRecord,
) -> Result<EvaluatorOutcome, EvaluatorError> {
    let bytes = serde_json::to_vec(&record).map_err(|error| {
        EvaluatorError::Store(format!("the record does not serialize: {error}"))
    })?;
    // Owned until the event that names this digest is appended below. An event that already
    // exists for this id is itself the reference, which is why a reuse adopts right away.
    let put = store
        .put_blob_owned(&bytes)
        .map_err(|error| EvaluatorError::Store(error.to_string()))?;
    let digest = put.digest().to_string();
    let event_id = verdict_event_id(
        &record.goal_id,
        record.goal_revision,
        &record.subject_digest,
    );
    let exists = store
        .event_by_id(&event_id)
        .map_err(|error| EvaluatorError::Store(error.to_string()))?
        .is_some();
    if !exists {
        let payload = json!({
            "kind": EVALUATOR_EVENT_KIND,
            "evaluatorId": record.evaluator_id,
            "goalId": record.goal_id,
            "goalRevision": record.goal_revision,
            "parentTurnId": record.parent_turn_id,
            "subjectDigest": record.subject_digest,
            "verdict": record.verdict.as_str(),
            "evidenceRef": format!("blob:{digest}"),
            "evidenceDigest": digest,
        });
        store
            .append_events(vec![NewEvent::new(
                event_id.clone(),
                Category::Branch,
                identity,
                payload,
            )])
            .map_err(|error| EvaluatorError::Store(error.to_string()))?;
    }
    put.adopt();
    Ok(EvaluatorOutcome {
        record,
        evidence_ref: format!("blob:{digest}"),
        evidence_digest: digest,
        event_id,
        reused: false,
    })
}

// ---------------------------------------------------------------------------
// The request, the answer, and the guards
// ---------------------------------------------------------------------------

const INSTRUCTION: &str = "\
You are an independent evaluator. You did not do this work, you have no tools, and you cannot \
run anything: the goal objective, the criteria and the material below are all you have.

Decide one question: does the material prove every required requirement of the goal objective \
and every required machine-checkable criterion, at the revision stated?

The goal objective is authoritative. The criteria are the standard you judge against, but they \
may be incomplete: if the goal objective states a required requirement that has no criterion, or \
that the criteria do not cover, that is a required_gap — do not answer \"pass\".

Answer with exactly one JSON object and nothing else:
{\"verdict\":\"pass\"|\"fail\"|\"unknown\",\"reason\":\"one sentence\",\"findings\":[{\"criterionId\":\"...\",\"message\":\"...\",\"coverage\":\"required_gap\"|\"missing_evidence\"|\"optional_suggestion\"|\"out_of_scope\"}]}

Rules:
- \"pass\" only when the material itself proves every required criterion you can inspect and \
every required requirement of the goal objective. A missing artifact, an unreadable evidence \
reference or a rubric you were not shown is not proof: answer \"unknown\".
- \"fail\" when the material contradicts a required criterion or a required goal requirement, \
or when a required goal requirement is not covered by the criteria.
- \"unknown\" when the material does not let you decide. Never guess \"pass\".
- Use \"coverage\" on a finding to classify it:
  - \"required_gap\": a required goal requirement is missing from the criteria or not covered \
by the material; this blocks \"pass\" and is a failure.
  - \"missing_evidence\": a required criterion or goal requirement is verifiable but the \
material does not prove it; this blocks \"pass\" and leaves the answer \"unknown\".
  - \"optional_suggestion\": an improvement that is not required; it does not change the verdict.
  - \"out_of_scope\": a concern outside the goal objective and criteria; it does not change the verdict.
  Use \"criterionId\":\"goal\" for a finding about the goal objective rather than one criterion.
- A criterion of kind \"check\" is executed by the engine, not by you: judge the deliverable \
against its statement and never claim that a command passed.
- A criterion of kind \"manual\" is a person's decision. It never makes your verdict \"pass\" and \
it never makes it \"fail\" on its own; the user's explicit attestation is still required.";

pub(super) fn render_material(request: &EvaluatorRequest) -> Material {
    let criteria = serde_json::to_string_pretty(&request.criteria).unwrap_or_default();
    let rubrics = serde_json::to_string_pretty(
        &request
            .rubrics
            .iter()
            .map(|rubric| {
                json!({
                    "criterionId": rubric.criterion_id,
                    "verified": rubric.verified,
                    "truncated": rubric.truncated,
                    "note": rubric.note,
                    "text": rubric.text,
                })
            })
            .collect::<Vec<_>>(),
    )
    .unwrap_or_default();
    let artifacts = serde_json::to_string_pretty(
        &request
            .artifacts
            .iter()
            .map(|artifact| {
                json!({
                    "criterionId": artifact.criterion_id,
                    "path": artifact.path,
                    "digest": artifact.digest,
                    "bytes": artifact.bytes,
                    "truncated": artifact.truncated,
                    "note": artifact.note,
                    "content": artifact.content,
                })
            })
            .collect::<Vec<_>>(),
    )
    .unwrap_or_default();
    let evidence = serde_json::to_string_pretty(
        &request
            .evidence
            .iter()
            .map(|item| {
                json!({
                    "criterionId": item.criterion_id,
                    "goalRevision": item.goal_revision,
                    "attempt": item.attempt,
                    "independence": item.independence,
                    "passed": item.passed,
                    "evidenceRef": item.evidence_ref,
                    "truncated": item.truncated,
                    "content": item.content,
                })
            })
            .collect::<Vec<_>>(),
    )
    .unwrap_or_default();

    let goal_source =
        serde_json::to_string_pretty(&request.goal_source).unwrap_or_else(|_| "{}".into());
    let body = format!(
        "Goal: {} at revision {}\nSubject digest: {}\nParent turn: {}\n\n\
Goal objective (the authoritative requirement the criteria must cover):\n{}\n\n\
Goal revision source:\n{goal_source}\n\n\
Criteria (the standard you judge against):\n{criteria}\n\n\
Pinned rubrics:\n{rubrics}\n\n\
Artifacts (read from disk now):\n{artifacts}\n\n\
Evidence references (the goal's own record at this revision):\n{evidence}",
        request.goal_id,
        request.goal_revision,
        request.subject_digest,
        request.parent_turn_id,
        request.goal_objective,
    );
    let truncated =
        request.material_truncated || request.artifacts.iter().any(|artifact| artifact.truncated);
    let digest = sha256_digest(body.as_bytes());
    Material {
        text: body.clone(),
        record: EvaluatorMaterialRecord {
            digest,
            bytes: body.len() as u64,
            truncated,
            artifacts: request
                .artifacts
                .iter()
                .map(|artifact| artifact.path.clone())
                .collect(),
            evidence: request
                .evidence
                .iter()
                .map(|item| item.criterion_id.clone())
                .collect(),
            note: truncated.then(|| {
                "the material was cut at the review material bound; what did not fit is not \
                 part of this verdict"
                    .to_string()
            }),
        },
    }
}

pub(super) struct Material {
    pub(super) text: String,
    pub(super) record: EvaluatorMaterialRecord,
}

fn no_machine_criteria(request: &EvaluatorRequest) -> bool {
    !request
        .criteria
        .iter()
        .any(|criterion| criterion.required && criterion.kind != CriterionKind::Manual)
}

/// True when this request gives the evaluator required model-reviewable material to judge.
/// The acceptance's own required-artifact/rubric predicate decides whether a model judgement is
/// required; a manual-only or check-only goal has nothing for the independent evaluator to
/// decide and keeps its existing completion contract even when optional files or prior evidence
/// are present.
pub(super) fn judges_required_coverage(
    acceptance: &super::AcceptanceSpec,
    request: &EvaluatorRequest,
) -> bool {
    acceptance.has_required_reviewable()
        && !(request.artifacts.is_empty()
            && request.evidence.is_empty()
            && request.rubrics.is_empty())
}

/// The one place "a required criterion's material is incomplete" is decided.
///
/// A criterion is unproven when the snapshot does not hold the whole material that criterion
/// rests on — unreadable, or read and cut at a bound. The three ways a deliverable can be
/// incomplete are named here so a caller cannot forget one:
///
/// * an artifact with no bytes (`digest == None`) or whose content was clipped
///   (`truncated`), whether by the file bound or by what was left of the material budget;
/// * a rubric whose bytes do not hash to the pinned text, or whose text was clipped;
/// * for a rubric that fell back to the goal's own evidence, an evidence reference that was
///   unreadable or clipped.
///
/// Criteria that are not required are deliberately absent: their truncation is recorded in
/// the material but does not void a verdict about the required ones. `check` is absent for a
/// different reason: its proof is the engine's own run, so a clipped command transcript is
/// routine output, not an unproven deliverable.
pub(super) fn unproven_criteria(request: &EvaluatorRequest) -> Vec<String> {
    request
        .criteria
        .iter()
        .filter(|criterion| criterion.required)
        .filter(|criterion| match criterion.kind {
            CriterionKind::Artifact => !request.artifacts.iter().any(|artifact| {
                artifact.criterion_id == criterion.id
                    && artifact.digest.is_some()
                    && !artifact.truncated
            }),
            CriterionKind::Rubric => {
                let verified = request.rubrics.iter().any(|rubric| {
                    rubric.criterion_id == criterion.id && rubric.verified && !rubric.truncated
                });
                let evidenced = request.evidence.iter().any(|item| {
                    item.criterion_id == criterion.id
                        && item.passed
                        && item.goal_revision == request.goal_revision
                        && item.content.is_some()
                        && !item.truncated
                });
                !verified && !evidenced
            }
            _ => false,
        })
        .map(|criterion| criterion.id.clone())
        .collect()
}

/// Whether the file at `path` no longer hashes to the digest a reader recorded.
///
/// One rule for every later question about a reviewed file: resolve it the way the request
/// did, read it, hash it. A path that cannot be resolved or read cannot prove the bytes the
/// verdict vouched for, so it counts as moved.
fn bytes_moved(workspace: &Path, path: &str, digest: &str) -> bool {
    let Ok(resolved) = resolve_artifact(workspace, path) else {
        return true;
    };
    std::fs::read(resolved).map_or(true, |bytes| sha256_digest(&bytes) != digest)
}

/// Declared artifacts whose bytes no longer match the snapshot this request read.
///
/// Checked after the model answers and before the verdict is filed: a concurrent publish
/// during the evaluation makes the answer a statement about a version that is no longer
/// there. Only artifacts with a recorded digest can be compared; an artifact that was
/// already unreadable is covered by [`unproven_criteria`], not by this check.
pub(super) fn changed_artifacts(request: &EvaluatorRequest, workspace: &Path) -> Vec<String> {
    request
        .artifacts
        .iter()
        .filter_map(|artifact| {
            let digest = artifact.digest.as_deref()?;
            bytes_moved(workspace, &artifact.path, digest).then(|| artifact.path.clone())
        })
        .collect()
}

/// Reviewed material whose bytes no longer match the digest the evaluator read.
///
/// The same rule as [`changed_artifacts`], asked later: at attestation and on resume the
/// review is long over, and the only question left is whether the files it vouched for are
/// still the ones on disk. Re-reading by path is what makes a file inside a directory the
/// workspace walk ignores — an artifact under `target/` — detectable at all.
pub(super) fn changed_materials(workspace: &Path, materials: &[(String, String)]) -> Vec<String> {
    materials
        .iter()
        .filter(|(path, digest)| bytes_moved(workspace, path, digest))
        .map(|(path, _)| path.clone())
        .collect()
}

/// What one evaluation attempt produced, before it becomes a record.
struct Attempt {
    verdict: EvaluatorVerdict,
    reason: Option<String>,
    findings: Vec<EvaluatorFinding>,
    parse: EvaluatorParse,
    parse_reason: Option<String>,
    raw: String,
    messages: u64,
}

impl Attempt {
    /// No model answer exists, and the reason says why. `unknown` is the only verdict a
    /// non-attempt can carry.
    fn unattempted(reason: &str) -> Attempt {
        Attempt {
            verdict: EvaluatorVerdict::Unknown,
            reason: Some(reason.to_string()),
            findings: Vec::new(),
            parse: EvaluatorParse::NotAttempted,
            parse_reason: None,
            raw: String::new(),
            messages: 0,
        }
    }

    fn answered(raw: String) -> Attempt {
        let answer = parse_answer(&raw);
        Attempt {
            verdict: answer.verdict,
            reason: answer.reason,
            findings: answer.findings,
            parse: answer.parse,
            parse_reason: answer.parse_reason,
            raw,
            messages: 1,
        }
    }
}

struct Answer {
    verdict: EvaluatorVerdict,
    reason: Option<String>,
    findings: Vec<EvaluatorFinding>,
    parse: EvaluatorParse,
    parse_reason: Option<String>,
}

/// Parses one answer without ever turning an unreadable or embedded object into a verdict.
///
/// The whole answer must be one complete JSON object or one complete code fence holding that
/// object; prose around an example object is rejected. A finding's coverage is parsed apart
/// from its display fields: recognized blocking coverage survives a missing or empty message or
/// criterionId (the guard still applies), while a coverage value that cannot be read makes the
/// answer unparsable, hence `unknown` — never `pass`.
fn parse_answer(raw: &str) -> Answer {
    let unknown = |parse_reason: String| Answer {
        verdict: EvaluatorVerdict::Unknown,
        reason: None,
        findings: Vec::new(),
        parse: EvaluatorParse::Unparsable,
        parse_reason: Some(parse_reason),
    };
    let value = match answer_object(raw) {
        Ok(value) => value,
        Err(reason) => return unknown(reason),
    };
    let Some(text) = value["verdict"].as_str() else {
        return unknown("the answer states no verdict".into());
    };
    let Some(verdict) = EvaluatorVerdict::parse(text) else {
        return unknown(format!("the verdict {text:?} is outside pass|fail|unknown"));
    };
    let findings = match parse_findings(&value) {
        Ok(findings) => findings,
        Err(reason) => return unknown(reason),
    };
    let mut answer = Answer {
        verdict,
        reason: value["reason"]
            .as_str()
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .map(str::to_string),
        findings,
        parse: EvaluatorParse::Parsed,
        parse_reason: None,
    };
    apply_coverage_guard(&mut answer);
    answer
}

/// The complete JSON object an answer may be: the whole answer is that object, or the whole
/// answer is one complete code fence holding it. An object quoted inside prose is not an answer.
fn answer_object(raw: &str) -> Result<Value, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("the answer is empty".into());
    }
    let candidate = if trimmed.starts_with('{') {
        trimmed
    } else if let Some(body) = complete_fence_body(trimmed) {
        body
    } else {
        return Err(
            "the answer is neither one complete JSON object nor one complete code fence".into(),
        );
    };
    let value: Value = serde_json::from_str(candidate)
        .map_err(|error| format!("the answer is not one complete JSON object: {error}"))?;
    if !value.is_object() {
        return Err("the answer is not a JSON object".into());
    }
    Ok(value)
}

/// The body of one complete fenced code block, when the whole answer is that fence. The opening
/// fence may carry no tag or `json`; anything else is not a JSON answer fence.
fn complete_fence_body(trimmed: &str) -> Option<&str> {
    const FENCE: &str = "```";
    if trimmed.len() < 2 * FENCE.len() || !trimmed.starts_with(FENCE) || !trimmed.ends_with(FENCE) {
        return None;
    }
    let inner = &trimmed[FENCE.len()..trimmed.len() - FENCE.len()];
    let first_line_end = inner.find('\n').unwrap_or(inner.len());
    let first_line = &inner[..first_line_end];
    let after_first = if first_line_end < inner.len() {
        &inner[first_line_end + 1..]
    } else {
        ""
    };
    if let Some(open) = first_line.find('{') {
        let tag = first_line[..open].trim();
        if !(tag.is_empty() || tag.eq_ignore_ascii_case("json")) {
            return None;
        }
        return Some(inner[open..].trim());
    }
    let tag = first_line.trim();
    if !(tag.is_empty() || tag.eq_ignore_ascii_case("json")) {
        return None;
    }
    let body = after_first.trim();
    (!body.is_empty()).then_some(body)
}

/// Finds the findings that classify goal coverage. A recognizable coverage is kept even when
/// its display fields are missing or empty; an unreadable coverage (non-string or outside the
/// closed set) makes the answer unparsable because it might have named a required gap.
fn parse_findings(value: &Value) -> Result<Vec<EvaluatorFinding>, String> {
    let Some(findings_value) = value.get("findings") else {
        return Ok(Vec::new());
    };
    let items = findings_value
        .as_array()
        .ok_or_else(|| "findings is not an array".to_string())?;
    let mut findings = Vec::with_capacity(items.len());
    for (index, item) in items.iter().enumerate() {
        let object = item
            .as_object()
            .ok_or_else(|| format!("finding {index} is not a JSON object"))?;
        let coverage = match object.get("coverage") {
            None => None,
            Some(Value::String(text)) => Some(
                EvaluatorCoverage::parse(text)
                    .ok_or_else(|| format!("finding {index} names an unknown coverage {text:?}"))?,
            ),
            Some(other) => {
                return Err(format!(
                    "finding {index} has a non-string coverage: {other}"
                ))
            }
        };
        let criterion = object
            .get("criterionId")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|criterion| !criterion.is_empty());
        let message = object
            .get("message")
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or_default();
        match coverage {
            Some(coverage) => findings.push(EvaluatorFinding {
                criterion_id: criterion.unwrap_or("goal").to_string(),
                message: message.to_string(),
                coverage: Some(coverage),
            }),
            None => {
                if let Some(criterion) = criterion {
                    if !message.is_empty() {
                        findings.push(EvaluatorFinding {
                            criterion_id: criterion.to_string(),
                            message: message.to_string(),
                            coverage: None,
                        });
                    }
                }
            }
        }
    }
    Ok(findings)
}

/// Maps coverage findings onto the existing three-valued verdict so a model sentence cannot
/// hide a confirmed gap or missing evidence behind `pass`. Optional suggestions and
/// out-of-scope notes stay advice only.
fn apply_coverage_guard(answer: &mut Answer) {
    let has = |kind: EvaluatorCoverage| {
        answer
            .findings
            .iter()
            .any(|finding| finding.coverage == Some(kind))
    };
    let detail = |kind: EvaluatorCoverage| {
        answer
            .findings
            .iter()
            .filter(|finding| finding.coverage == Some(kind))
            .map(|finding| {
                if finding.message.is_empty() {
                    finding.criterion_id.clone()
                } else {
                    format!("{}: {}", finding.criterion_id, finding.message)
                }
            })
            .collect::<Vec<_>>()
            .join("; ")
    };
    if has(EvaluatorCoverage::RequiredGap) && answer.verdict != EvaluatorVerdict::Fail {
        answer.verdict = EvaluatorVerdict::Fail;
        append_reason(
            &mut answer.reason,
            &format!(
                "required goal coverage gap: {}",
                detail(EvaluatorCoverage::RequiredGap)
            ),
        );
    } else if has(EvaluatorCoverage::MissingEvidence) && answer.verdict == EvaluatorVerdict::Pass {
        answer.verdict = EvaluatorVerdict::Unknown;
        append_reason(
            &mut answer.reason,
            &format!(
                "required evidence missing: {}",
                detail(EvaluatorCoverage::MissingEvidence)
            ),
        );
    }
}

fn append_reason(reason: &mut Option<String>, addition: &str) {
    *reason = Some(match reason.take() {
        Some(existing) if !existing.trim().is_empty() => format!("{existing}; {addition}"),
        _ => addition.to_string(),
    });
}

async fn call(
    provider: &dyn Provider,
    request_id: String,
    prompt: &str,
    max_tokens: u64,
    budget: &crate::review::ReviewBudget,
    cancel: CancelToken,
) -> Result<String, String> {
    crate::review::call_isolated(provider, request_id, prompt, max_tokens, budget, cancel)
        .await
        .map_err(|error| format!("{:?}: {}", error.class, error.message))
}

fn request_id(goal_id: &str, revision: u64) -> String {
    format!(
        "evaluator-request:{}-rev-{revision}",
        token(&crate::suffix(goal_id))
    )
}

fn evaluator_id(identity: &Identity, goal_id: &str, revision: u64) -> String {
    format!(
        "evaluator:{}-{}-rev-{revision}",
        token(&crate::suffix(&identity.instance_id)),
        token(&crate::suffix(goal_id))
    )
}

fn verdict_event_id(goal_id: &str, revision: u64, subject_digest: &str) -> String {
    format!(
        "event:evaluator-{}-rev-{revision}-{}",
        token(&crate::suffix(goal_id)),
        digest_token(subject_digest)
    )
}

fn digest_token(digest: &str) -> String {
    let hex = digest.strip_prefix("sha256:").unwrap_or(digest);
    hex.chars().take(16).collect()
}

/// A namespaced id's value: lowercase-safe, and short of the contract's 220-byte ceiling.
fn token(text: &str) -> String {
    let mut token: String = text
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '~' | '-') {
                ch
            } else {
                '-'
            }
        })
        .collect();
    token.truncate(160);
    let trimmed = token.trim_matches('-').to_string();
    if trimmed.is_empty() {
        "unknown".into()
    } else {
        trimmed
    }
}
