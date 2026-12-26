//! Independent review (P1-16): a second model call that reads what the turn really left.
//!
//! Until this module existed, `reviewer` was a role *label* — a name in
//! [`crate::config_service::FISH_ROLE_KINDS`] that a batch could dispatch work under. No
//! process read the workspace and judged the result, so "self review" was the same model
//! thinking again in the same conversation, with every tool still in its hand.
//!
//! What happens here instead, in order:
//!
//! 1. **Real material.** The subject's workspace is read from disk: `git diff` (plus the
//!    untracked files `git diff` cannot show) when the workspace is a repository, and
//!    otherwise the files this turn's own durable records name as written, each with its
//!    whole content. Nothing here takes the model's word for what it changed.
//! 2. **One isolated request.** The reviewer is a provider call with **no tools**, no
//!    conversation history and no attachment of any kind: one user message holding the
//!    review requirement and the material. Same provider as the turn — that is allowed and
//!    is not what independence means here; what it means is that the answer cannot have
//!    been helped along by the context that produced the work.
//! 3. **A structured answer, or `unclear`.** The answer must be one JSON object with
//!    `{verdict, findings:[{path, line?, severity, message}]}`. An answer that does not
//!    parse, names a verdict outside the closed set, or names a severity outside the closed
//!    set is `unclear` with the raw text kept — never `pass`.
//! 4. **Evidence, not a sentence.** The record (verdict, findings, parse state, material
//!    digests, the reviewer's raw text) is written to the store as a content-addressed blob
//!    and referenced by `reviewRef` = `blob:<sha256>`; a `turn_review` audit row names that
//!    reference so a process that restarted can find it. [`read_review`] reads it back.
//!
//! What a review is **not**: a verdict. The reviewer holds no write permission, cannot
//! advance a turn, and its conclusion decides nothing — `verification` is the judge
//! (`contracts/turn-lifecycle.md` L8). A `pass` here is advice that a person or a
//! verification criterion may act on. This is stated in `docs/review-independent.md` and is
//! the reason the record is filed under its own audit kind rather than as verification
//! evidence.

use std::fmt;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{Category, FinishReason};
use pet_kernel::ports::{
    ChatMessage, Provider, ProviderError, ProviderErrorClass, ProviderRequest, ProviderSink,
    RecordingSink, Role,
};
use pet_kernel::{CancelToken, Identity};
use pet_store::Store;

/// The version written into every review record. A reader that meets a higher number is
/// meeting a shape it does not know, and that is a fact about the record, not a defect.
pub const REVIEW_EVIDENCE_VERSION: &str = "pet-review-evidence-v1";

/// How much material one review may carry (bytes of rendered text).
///
/// A bound rather than a truncation nobody sees: what did not fit is named in
/// [`MaterialRecord::note`], and `truncated` is `true`, so a `pass` over a cut-off diff can
/// never read as a pass over the whole change.
pub const REVIEW_MATERIAL_MAX_BYTES: usize = 128 * 1024;

/// How much of one file the non-git path will read.
pub const REVIEW_FILE_MAX_BYTES: u64 = 48 * 1024;

/// Fallback output ceiling when neither the model declares one nor the budget configures
/// a cap. A model's declared `maxOutputTokens` is respected as-is; only an explicit
/// [`ReviewBudget::max_output_tokens`] narrows it.
pub const DEFAULT_REVIEW_OUTPUT_TOKENS: u64 = 8_192;

/// Default idle allowance for one reviewer/evaluator stream, in milliseconds. Matches the
/// loop's stream-idle default: any valid chunk or output delta resets the clock, so a live
/// long response is never cut off; only a silent stream is stopped. `Some(0)` or `None`
/// disables the idle watch and leaves the provider transport's own bounds.
pub const DEFAULT_REVIEW_IDLE_MS: u64 = 300_000;

/// The budget one independent review/evaluation request runs under.
///
/// Shared by `review.rs`, `goals/evaluator.rs` and the reviewer child task:
///
/// * `deadline_ms` is an optional explicit absolute backstop. `None` means no fixed wall
///   clock; the request is bounded by the idle watch/progress and the provider transport.
/// * `idle_ms` bounds how long the stream may say nothing before it is stopped.
/// * `max_output_tokens` is an optional explicit ceiling that only narrows a declared model
///   `maxOutputTokens`; it never raises a model's own declaration.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReviewBudget {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub deadline_ms: Option<u64>,
    #[serde(default = "default_idle_ms", skip_serializing_if = "Option::is_none")]
    pub idle_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_output_tokens: Option<u64>,
}

fn default_idle_ms() -> Option<u64> {
    Some(DEFAULT_REVIEW_IDLE_MS)
}

impl Default for ReviewBudget {
    fn default() -> Self {
        ReviewBudget {
            deadline_ms: None,
            idle_ms: Some(DEFAULT_REVIEW_IDLE_MS),
            max_output_tokens: None,
        }
    }
}

/// The actual output ceiling for one reviewer/evaluator request.
///
/// Precedence: a declared model `maxOutputTokens` is the base fact; an explicit
/// `configured_cap` may only narrow it. Only when neither exists does the fallback
/// [`DEFAULT_REVIEW_OUTPUT_TOKENS`] apply.
pub fn output_budget(provider: &dyn Provider, configured_cap: Option<u64>) -> u64 {
    let configured = configured_cap.filter(|cap| *cap > 0);
    let declared = provider
        .model_limits()
        .map(|limits| limits.max_output_tokens)
        .filter(|tokens| *tokens > 0);
    match (declared, configured) {
        (Some(declared), Some(cap)) => declared.min(cap),
        (Some(declared), None) => declared,
        (None, Some(cap)) => cap,
        (None, None) => DEFAULT_REVIEW_OUTPUT_TOKENS,
    }
    .max(1)
}

/// How long the `git` readers below may run before they are killed.
pub const REVIEW_GIT_TIMEOUT_MS: u64 = 10_000;

/// How many recent events the non-git path scans for the turn's own write records.
pub const REVIEW_EVENT_SCAN_LIMIT: u32 = 5_000;

/// The audit kind the reference is filed under (`Store::audit`).
pub const REVIEW_AUDIT_KIND: &str = "turn_review";

/// The review this is about: a finished turn (or a goal settlement), and where it worked.
///
/// The turn id is required: a review of "the workspace, sometime" has no material to be a
/// review *of*, and the non-git path derives its file list from that turn's records.
#[derive(Clone, Debug)]
pub struct ReviewSubject {
    /// The finished turn's identity. `turn_id` must be set.
    pub identity: Identity,
    pub workspace_root: PathBuf,
    /// Set when the turn is one attempt of a goal settlement, so the record joins the two.
    pub goal_id: Option<String>,
}

impl ReviewSubject {
    pub fn new(identity: Identity, workspace_root: impl Into<PathBuf>) -> ReviewSubject {
        ReviewSubject {
            identity,
            workspace_root: workspace_root.into(),
            goal_id: None,
        }
    }

    pub fn for_goal(mut self, goal_id: impl Into<String>) -> ReviewSubject {
        self.goal_id = Some(goal_id.into());
        self
    }
}

/// Why no review evidence exists, or why there is no material to review.
#[derive(Debug)]
pub enum ReviewError {
    /// The subject names no turn.
    NoTurn(String),
    /// The workspace could not be read (an absent root, a `git` that would not start).
    Material(String),
    /// The reviewer request itself failed. No evidence is written: nothing was judged.
    Provider(String),
    /// The evidence could not be made durable.
    Store(String),
}

impl fmt::Display for ReviewError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ReviewError::NoTurn(detail) => {
                write!(formatter, "review subject has no turn: {detail}")
            }
            ReviewError::Material(detail) => write!(formatter, "review material: {detail}"),
            ReviewError::Provider(detail) => write!(formatter, "reviewer call failed: {detail}"),
            ReviewError::Store(detail) => write!(formatter, "review evidence: {detail}"),
        }
    }
}

impl std::error::Error for ReviewError {}

/// The three answers a review may carry. Closed set: a fourth verdict is a schema change.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReviewVerdict {
    /// No defect is visible in the material.
    Pass,
    /// At least one defect is visible; the findings name it.
    Fail,
    /// The reviewer could not judge: an unparsable answer, a contradiction, or material
    /// that settles nothing. Never read as a pass.
    Unclear,
}

impl ReviewVerdict {
    fn parse(text: &str) -> Option<ReviewVerdict> {
        match text.trim().to_ascii_lowercase().as_str() {
            "pass" => Some(ReviewVerdict::Pass),
            "fail" => Some(ReviewVerdict::Fail),
            "unclear" => Some(ReviewVerdict::Unclear),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            ReviewVerdict::Pass => "pass",
            ReviewVerdict::Fail => "fail",
            ReviewVerdict::Unclear => "unclear",
        }
    }
}

/// How bad the reviewer says a finding is. Closed set, case-insensitive on the wire.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Severity {
    Error,
    Warning,
    Info,
}

impl Severity {
    fn parse(text: &str) -> Option<Severity> {
        match text.trim().to_ascii_lowercase().as_str() {
            "error" => Some(Severity::Error),
            "warning" => Some(Severity::Warning),
            "info" => Some(Severity::Info),
            _ => None,
        }
    }
}

/// One defect the reviewer reports. `path` is the reviewer's own text — advice a person
/// reads, not a machine-checked address — and `line` is optional because a finding about a
/// missing case has no line to sit on.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Finding {
    pub path: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub line: Option<u64>,
    pub severity: Severity,
    pub message: String,
}

/// Whether the answer was understood.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ParseState {
    /// The answer was one JSON object in the closed shape.
    Parsed,
    /// The answer was not, and the raw text is in the record. The verdict is `unclear`.
    Unparsable,
    /// No model call was made (there was no material to judge).
    NotAttempted,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ParseRecord {
    pub state: ParseState,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

impl ParseRecord {
    fn parsed() -> ParseRecord {
        ParseRecord {
            state: ParseState::Parsed,
            reason: None,
        }
    }

    fn unparsable(reason: impl Into<String>) -> ParseRecord {
        ParseRecord {
            state: ParseState::Unparsable,
            reason: Some(reason.into()),
        }
    }

    fn not_attempted(reason: impl Into<String>) -> ParseRecord {
        ParseRecord {
            state: ParseState::NotAttempted,
            reason: Some(reason.into()),
        }
    }
}

/// Where the material came from. Stated in the record because "a diff" and "the files this
/// turn wrote, whole" are different views of the same work.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MaterialSource {
    /// `git diff` of the workspace, plus the untracked files it cannot show.
    GitDiff,
    /// The files the turn's own records name as written, each read whole.
    TurnFiles,
    /// There was nothing to read.
    Nothing,
}

/// What was handed to the reviewer, with the digests that make it checkable.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MaterialRecord {
    pub source: MaterialSource,
    /// `sha256` of the rendered material exactly as it was sent.
    pub digest: String,
    pub bytes: u64,
    /// True when the material was cut at [`REVIEW_MATERIAL_MAX_BYTES`] (or one file at
    /// [`REVIEW_FILE_MAX_BYTES`]): the reviewer did not see everything.
    pub truncated: bool,
    /// The files the material covers, as the material names them.
    pub files: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
}

/// What the request was allowed to be. Filed so the claim "no tools, no history" is
/// checkable in the record instead of being a comment in this file.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReviewerRecord {
    pub provider_id: String,
    pub model_id: String,
    /// Always 0: the reviewer holds no tool. Recorded, not asserted.
    pub tools_offered: u64,
    /// Always 1: one user message, which is the requirement and the material.
    pub message_count: u64,
    /// Always false: the request carries none of the conversation that produced the work.
    pub conversation_context: bool,
    pub max_tokens: u64,
    /// The configured absolute deadline this request ran under, when one was configured.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub deadline_ms: Option<u64>,
    /// The configured idle allowance this request ran under.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub idle_ms: Option<u64>,
}

/// The whole review, as it was written to the store.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReviewEvidenceRecord {
    pub schema_version: String,
    pub review_id: String,
    pub turn_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub goal_id: Option<String>,
    pub verdict: ReviewVerdict,
    pub findings: Vec<Finding>,
    pub parse: ParseRecord,
    pub material: MaterialRecord,
    pub reviewer: ReviewerRecord,
    /// The reviewer's answer, verbatim — including when it did not parse.
    pub raw: String,
    /// Why this verdict is what it is, when the verdict is not simply the reviewer's word.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    pub recorded_at: String,
}

/// What the caller gets: the content address of the evidence and the record behind it.
#[derive(Clone, Debug, PartialEq)]
pub struct ReviewEvidence {
    /// `blob:<sha256>` — the same spelling verification evidence uses.
    pub review_ref: String,
    pub review_digest: String,
    pub record: ReviewEvidenceRecord,
}

/// Reviews one finished turn: read the real material, ask an isolated model, file the answer.
///
/// `cancel` is the reviewer's own token. A cancelled or failed request returns
/// [`ReviewError::Provider`] and writes **nothing** — a review that did not happen must not
/// leave a record that could be read as `unclear` where the truth is "never asked".
pub async fn review_turn(
    provider: &Arc<dyn Provider>,
    store: &Store,
    subject: &ReviewSubject,
    cancel: CancelToken,
) -> Result<ReviewEvidence, ReviewError> {
    review_turn_with_budget(provider, store, subject, cancel, &ReviewBudget::default()).await
}

/// [`review_turn`] with an explicit budget.
pub async fn review_turn_with_budget(
    provider: &Arc<dyn Provider>,
    store: &Store,
    subject: &ReviewSubject,
    cancel: CancelToken,
    budget: &ReviewBudget,
) -> Result<ReviewEvidence, ReviewError> {
    let turn_id = subject
        .identity
        .turn_id
        .clone()
        .ok_or_else(|| ReviewError::NoTurn("the identity carries no turn id".to_string()))?;
    let collected = {
        let store = store.clone();
        let subject = subject.clone();
        // `git` and the file reads are blocking, and a review is a step inside an async
        // turn: it must not hold a runtime worker while a child process runs.
        tokio::task::spawn_blocking(move || collect_material(&store, &subject))
            .await
            .map_err(|error| ReviewError::Material(format!("material task failed: {error}")))??
    };
    let material = MaterialRecord {
        source: collected.source,
        digest: sha256_digest(collected.text.as_bytes()),
        bytes: collected.text.len() as u64,
        truncated: collected.truncated,
        files: collected.files.clone(),
        note: collected.note.clone(),
    };

    let mut reason: Option<String> = None;
    let (verdict, findings, parse, raw, reviewer) = if collected.source == MaterialSource::Nothing {
        // Nothing to read is not a pass: "I saw no changes" and "there were no changes I
        // could see" are the same sentence, and only one of them is a review.
        let note = collected
            .note
            .clone()
            .unwrap_or_else(|| "no material".to_string());
        (
            ReviewVerdict::Unclear,
            Vec::new(),
            ParseRecord::not_attempted(format!("no_material: {note}")),
            String::new(),
            ReviewerRecord {
                provider_id: provider.provider_id().to_string(),
                model_id: provider.default_model_id().to_string(),
                tools_offered: 0,
                message_count: 0,
                conversation_context: false,
                max_tokens: 0,
                deadline_ms: budget.deadline_ms,
                idle_ms: budget.idle_ms,
            },
        )
    } else {
        let prompt = reviewer_prompt(&collected, subject);
        let reviewer = ReviewerRecord {
            provider_id: provider.provider_id().to_string(),
            model_id: provider.default_model_id().to_string(),
            tools_offered: 0,
            message_count: 1,
            conversation_context: false,
            max_tokens: output_budget(provider.as_ref(), budget.max_output_tokens),
            deadline_ms: budget.deadline_ms,
            idle_ms: budget.idle_ms,
        };
        let raw = call_reviewer(
            provider,
            &turn_id,
            &prompt,
            reviewer.max_tokens,
            budget,
            cancel,
        )
        .await?;
        let (verdict, findings, parse) = parse_answer(&raw);
        (verdict, findings, parse, raw, reviewer)
    };

    // A pass that also reports an error is not a pass; it is a reviewer contradicting
    // itself, and reading it as a green light is exactly the rubber stamp this module
    // exists to replace.
    let mut verdict = verdict;
    if verdict == ReviewVerdict::Pass && findings.iter().any(|f| f.severity == Severity::Error) {
        verdict = ReviewVerdict::Unclear;
        reason = Some(
            "contradictory_pass: the answer said pass and also reported an error finding"
                .to_string(),
        );
    }

    let record = ReviewEvidenceRecord {
        schema_version: REVIEW_EVIDENCE_VERSION.to_string(),
        review_id: format!("review:{}", turn_suffix(&turn_id)),
        turn_id,
        goal_id: subject.goal_id.clone(),
        verdict,
        findings,
        parse,
        material,
        reviewer,
        raw,
        reason,
        recorded_at: pet_kernel::time::now_rfc3339_millis(),
    };
    let bytes = serde_json::to_vec_pretty(&record).map_err(|error| {
        ReviewError::Store(format!("review record does not serialize: {error}"))
    })?;
    // Owned until the audit below names the digest: the audit row is the only way a second
    // process finds this evidence, so the bytes must not be collectable before it commits.
    let put = store
        .put_blob_owned(&bytes)
        .map_err(|error| ReviewError::Store(error.to_string()))?;
    let digest = put.digest().to_string();
    let review_ref = format!("blob:{digest}");
    // The reference is filed under its own audit kind, so a second process can find the
    // evidence without being handed the digest. It is deliberately not a
    // `verification_evidence` event: a review is advice, and a reader that saw this record
    // under that category would read it as the judge's verdict.
    store
        .audit(
            REVIEW_AUDIT_KIND,
            json!({
                "reviewId": record.review_id,
                "turnId": record.turn_id,
                "goalId": record.goal_id,
                "verdict": record.verdict.as_str(),
                "parseState": record.parse.state,
                "reviewRef": review_ref,
                "reviewDigest": digest,
                "materialSource": record.material.source,
                "materialDigest": record.material.digest,
            }),
        )
        .map_err(|error| ReviewError::Store(error.to_string()))?;
    put.adopt();
    Ok(ReviewEvidence {
        review_ref,
        review_digest: digest,
        record,
    })
}

/// Reads a record back from its `reviewRef`.
///
/// Content addressing is the check: the bytes must hash to the digest in the reference, and
/// a reference this build cannot read as a review record is refused by name rather than
/// returned half-parsed.
pub fn read_review(store: &Store, review_ref: &str) -> Result<ReviewEvidenceRecord, String> {
    let Some(digest) = review_ref.strip_prefix("blob:") else {
        return Err(format!("a review ref is blob:<sha256>, not {review_ref:?}"));
    };
    if !pet_kernel::canonical::is_digest(digest) {
        return Err(format!("{digest:?} is not a sha256 digest"));
    }
    let bytes = store
        .get_blob(digest)
        .map_err(|error| format!("review evidence {review_ref} could not be read: {error}"))?;
    let observed = sha256_digest(&bytes);
    if observed != digest {
        return Err(format!(
            "review evidence {review_ref} reads back as {observed}: the bytes are not the \
             ones the reference names"
        ));
    }
    serde_json::from_slice(&bytes)
        .map_err(|error| format!("review evidence {review_ref} is not a review record: {error}"))
}

// ---------------------------------------------------------------------------
// The reviewer call
// ---------------------------------------------------------------------------

/// A sink that keeps the provider's output and stamps the last observable progress.
///
/// Every valid wire chunk, delta or usage frame resets the idle clock; a connection that
/// goes silent is stopped by the watchdog, while a long stream that keeps talking lives.
struct ProgressSink {
    inner: RecordingSink,
    activity: Arc<Mutex<Instant>>,
}

impl ProgressSink {
    fn touch(&self) {
        if let Ok(mut at) = self.activity.lock() {
            *at = Instant::now();
        }
    }
}

impl ProviderSink for ProgressSink {
    fn on_text(&mut self, delta: &str) {
        self.inner.on_text(delta);
        self.touch();
    }

    fn on_reasoning(&mut self, delta: &str) {
        self.inner.on_reasoning(delta);
        self.touch();
    }

    fn on_tool_call(&mut self, draft: pet_kernel::ports::ToolCallDraft) {
        self.inner.on_tool_call(draft);
        self.touch();
    }

    fn on_usage(&mut self, usage: pet_kernel::ports::Usage) {
        self.inner.on_usage(usage);
        self.touch();
    }

    fn on_wire_event(&mut self) {
        ProviderSink::on_wire_event(&mut self.inner);
        self.touch();
    }
}

/// One isolated reviewer/evaluator request under a shared budget.
///
/// The request carries no tools and one user message. An explicit `deadline_ms` is passed
/// to the provider as the request's own deadline; otherwise the provider transport plus
/// the progress-aware idle watch bound it. The returned error message keeps the adapter's
/// class so callers can report it the same way they did before.
pub(crate) async fn call_isolated(
    provider: &dyn Provider,
    request_id: String,
    prompt: &str,
    max_tokens: u64,
    budget: &ReviewBudget,
    cancel: CancelToken,
) -> Result<String, ProviderError> {
    let activity = Arc::new(Mutex::new(Instant::now()));
    let mut sink = ProgressSink {
        inner: RecordingSink::default(),
        activity: Arc::clone(&activity),
    };
    let scoped = cancel.child();
    let idle = budget
        .idle_ms
        .filter(|ms| *ms > 0)
        .map(Duration::from_millis);
    let request = ProviderRequest {
        request_id,
        provider_id: provider.provider_id().to_string(),
        model_id: provider.default_model_id().to_string(),
        // The whole isolation is this one line: one user message, built from the material.
        messages: vec![ChatMessage::new(Role::User, prompt)],
        // And this one: the reviewer/evaluator is offered nothing it could call.
        tools: Vec::new(),
        max_tokens,
        reasoning_enabled: false,
        // One isolated call shares a deadline across the initial POST and transport retries.
        attempts_remaining: pet_providers::RetryPolicy::default()
            .max_retries
            .saturating_add(1),
        deadline_ms: budget.deadline_ms.filter(|ms| *ms > 0),
    };
    let idle_wait = async {
        match idle {
            Some(idle) => loop {
                let tick = (idle / 8).clamp(Duration::from_millis(5), Duration::from_millis(250));
                tokio::time::sleep(tick).await;
                let silent = activity.lock().map(|at| at.elapsed()).unwrap_or_default();
                if silent >= idle {
                    return idle;
                }
            },
            None => std::future::pending().await,
        }
    };
    tokio::pin!(idle_wait);
    tokio::select! {
        biased;
        outcome = provider.stream(request, &mut sink, scoped.clone()) => match outcome {
            Ok(outcome) => {
                let sink_calls = sink.inner.tool_calls.len();
                if outcome.finish_reason != FinishReason::Stop
                    || !outcome.tool_calls.is_empty()
                    || sink_calls > 0
                {
                    return Err(ProviderError::new(
                        ProviderErrorClass::Protocol,
                        format!(
                            "isolated call has no final answer: finish_reason {:?}, {} tool \
                             call(s) in the outcome, {} delivered to the sink",
                            outcome.finish_reason,
                            outcome.tool_calls.len(),
                            sink_calls,
                        ),
                    ));
                }
                Ok(if outcome.text.trim().is_empty() {
                    sink.inner.text
                } else {
                    outcome.text
                })
            }
            Err(error) => Err(error),
        },
        idle = &mut idle_wait => {
            scoped.cancel(
                "review_idle_timeout",
                &pet_kernel::time::now_rfc3339_millis(),
            );
            Err(ProviderError::new(
                ProviderErrorClass::Transport,
                format!(
                    "review request idle timeout: no output or progress for {} ms",
                    idle.as_millis()
                ),
            ))
        }
    }
}

/// One request: the requirement and the material, no tools, no history.
async fn call_reviewer(
    provider: &Arc<dyn Provider>,
    turn_id: &str,
    prompt: &str,
    max_tokens: u64,
    budget: &ReviewBudget,
    cancel: CancelToken,
) -> Result<String, ReviewError> {
    call_isolated(
        provider.as_ref(),
        format!("review-request:{}", turn_suffix(turn_id)),
        prompt,
        max_tokens,
        budget,
        cancel,
    )
    .await
    .map_err(|error| ReviewError::Provider(format!("{:?}: {}", error.class, error.message)))
}

/// The one message the reviewer sees.
fn reviewer_prompt(material: &Collected, subject: &ReviewSubject) -> String {
    let scope = match material.source {
        MaterialSource::GitDiff => {
            "the workspace's uncommitted changes (git diff, plus untracked files in full)"
        }
        MaterialSource::TurnFiles => {
            "the files this turn's own records say it wrote, each file in full as it is now"
        }
        MaterialSource::Nothing => "nothing",
    };
    let workspace = pet_kernel::paths::display_path(&subject.workspace_root);
    format!(
        "You are an independent reviewer. A finished turn (turn {turn}) worked in {workspace}.\n\
         You have no tools, you cannot run anything, and you may not change any file: your \
         answer is advice, and another process decides.\n\
         Review requirement: find the defects in the material below — boundary conditions, \
         error handling, and behaviour that contradicts what the surrounding code says — and \
         report none that the material does not show.\n\
         Material: {scope}.\n\
         Answer with one JSON object and nothing else:\n\
         {{\"verdict\":\"pass|fail|unclear\",\"findings\":[{{\"path\":\"<a path the material \
         names>\",\"line\":<optional 1-based line number>,\"severity\":\"error|warning|info\",\
         \"message\":\"<one sentence>\"}}]}}\n\
         \n\
         --- material begins ---\n\
         {text}--- material ends ---\n",
        turn = subject.identity.turn_id.as_deref().unwrap_or_default(),
        text = material.text,
    )
}

/// What one answer means.
///
/// All or nothing on purpose: an answer whose findings are half-readable is an answer this
/// build did not understand, and keeping the readable half would file findings nobody stood
/// behind while telling the caller the reviewer's verdict survived.
fn parse_answer(raw: &str) -> (ReviewVerdict, Vec<Finding>, ParseRecord) {
    let Some(object) = json_object_slice(raw) else {
        return (
            ReviewVerdict::Unclear,
            Vec::new(),
            ParseRecord::unparsable("no_json_object: the answer holds no {...} object"),
        );
    };
    let wire: WireAnswer = match serde_json::from_str(object) {
        Ok(wire) => wire,
        Err(error) => {
            return (
                ReviewVerdict::Unclear,
                Vec::new(),
                ParseRecord::unparsable(format!("schema: {error}")),
            );
        }
    };
    let Some(verdict) = ReviewVerdict::parse(&wire.verdict) else {
        return (
            ReviewVerdict::Unclear,
            Vec::new(),
            ParseRecord::unparsable(format!(
                "unknown_verdict: {:?} is not pass, fail or unclear",
                wire.verdict
            )),
        );
    };
    let mut findings = Vec::with_capacity(wire.findings.len());
    for finding in wire.findings {
        let Some(severity) = Severity::parse(&finding.severity) else {
            return (
                ReviewVerdict::Unclear,
                Vec::new(),
                ParseRecord::unparsable(format!(
                    "unknown_severity: {:?} is not error, warning or info",
                    finding.severity
                )),
            );
        };
        if finding.path.trim().is_empty() || finding.message.trim().is_empty() {
            return (
                ReviewVerdict::Unclear,
                Vec::new(),
                ParseRecord::unparsable(
                    "incomplete_finding: a finding needs a non-empty path and message",
                ),
            );
        }
        findings.push(Finding {
            path: finding.path,
            line: finding.line,
            severity,
            message: finding.message,
        });
    }
    (verdict, findings, ParseRecord::parsed())
}

#[derive(Deserialize)]
struct WireAnswer {
    verdict: String,
    #[serde(default)]
    findings: Vec<WireFinding>,
}

#[derive(Deserialize)]
struct WireFinding {
    path: String,
    #[serde(default)]
    line: Option<u64>,
    severity: String,
    message: String,
}

/// The `{...}` span of an answer, which is the one thing a model is allowed to bury in a
/// fence or a sentence. Everything inside is then held to the schema.
pub(crate) fn json_object_slice(text: &str) -> Option<&str> {
    let start = text.find('{')?;
    let end = text.rfind('}')?;
    if end > start {
        Some(&text[start..=end])
    } else {
        None
    }
}

// ---------------------------------------------------------------------------
// Material
// ---------------------------------------------------------------------------

/// The rendered material, before its digest and its record exist.
struct Collected {
    source: MaterialSource,
    text: String,
    files: Vec<String>,
    truncated: bool,
    note: Option<String>,
}

impl Collected {
    fn nothing(note: impl Into<String>) -> Collected {
        Collected {
            source: MaterialSource::Nothing,
            text: String::new(),
            files: Vec::new(),
            truncated: false,
            note: Some(note.into()),
        }
    }
}

fn collect_material(store: &Store, subject: &ReviewSubject) -> Result<Collected, ReviewError> {
    if !subject.workspace_root.is_dir() {
        return Err(ReviewError::Material(format!(
            "workspace {} is not a directory",
            pet_kernel::paths::display_path(&subject.workspace_root)
        )));
    }
    if let Some(collected) = git_material(&subject.workspace_root)? {
        return Ok(collected);
    }
    turn_file_material(store, subject)
}

/// The repository view. `None` when the workspace is not inside a git work tree — including
/// when `git` itself could not be started, because "no repository" and "no git to ask" leave
/// this module with the same honest alternative: the turn's own file records.
fn git_material(workspace: &Path) -> Result<Option<Collected>, ReviewError> {
    match git_optional(workspace, &["rev-parse", "--is-inside-work-tree"])? {
        GitRun::Out(text) if text.trim().eq_ignore_ascii_case("true") => {}
        _ => return Ok(None),
    }
    let top = git(workspace, &["rev-parse", "--show-toplevel"])?
        .trim()
        .to_string();
    // `--no-pager` and `--no-ext-diff`: no pager to wait on, and no external diff driver
    // this code did not choose. `-- .` keeps the diff inside the workspace even when the
    // repository root is above it.
    let diff = git(
        workspace,
        &[
            "--no-pager",
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--",
            ".",
        ],
    )?;
    // `status.relativePaths` defaults to **true**, so a `git status` run inside a
    // subdirectory prints paths relative to that directory — while `git diff` prints paths
    // relative to the repository root. Two commands, two bases, in one material document:
    // joining a status path onto the repository root then reads a *different* file that
    // happens to share the name, and the reviewer is handed somebody else's bytes with a
    // heading that says otherwise. `-c status.relativePaths=false` puts both on the root.
    let status = git(
        workspace,
        &[
            "--no-pager",
            "-c",
            "status.relativePaths=false",
            "status",
            "--porcelain=v1",
            "-uall",
            "--",
            ".",
        ],
    )?;
    let mut untracked: Vec<String> = Vec::new();
    for line in status.lines() {
        if let Some(path) = line.strip_prefix("?? ") {
            let path = path.trim();
            if !path.is_empty() {
                untracked.push(path.to_string());
            }
        }
    }

    let mut files = diff_files(&diff);
    files.extend(untracked.iter().cloned());
    if diff.trim().is_empty() && untracked.is_empty() {
        return Ok(Some(Collected::nothing(
            "the workspace has no uncommitted change: git diff is empty and there is no \
             untracked file",
        )));
    }

    let mut text = String::new();
    text.push_str(&format!(
        "# Material: uncommitted changes (git diff, repository root {top})\n"
    ));
    if diff.trim().is_empty() {
        text.push_str("(git diff is empty: no tracked file differs from the index)\n");
    } else {
        text.push_str("```diff\n");
        text.push_str(&diff);
        if !diff.ends_with('\n') {
            text.push('\n');
        }
        text.push_str("```\n");
    }
    let mut truncated = false;
    if !untracked.is_empty() {
        text.push_str("\n# Untracked files, which `git diff` cannot show, whole content each\n");
        for path in &untracked {
            let absolute = Path::new(&top).join(path);
            let section = file_section(path, &absolute, REVIEW_FILE_MAX_BYTES);
            truncated |= section.truncated;
            text.push_str(&section.text);
        }
    }
    let (text, cut) = clip(text, REVIEW_MATERIAL_MAX_BYTES);
    let mut note = None;
    if cut {
        truncated = true;
        note = Some(format!(
            "material cut at {REVIEW_MATERIAL_MAX_BYTES} bytes: the reviewer did not see all \
             of it"
        ));
    }
    Ok(Some(Collected {
        source: MaterialSource::GitDiff,
        text,
        files,
        truncated,
        note,
    }))
}

/// The non-repository view: the files this turn's own records name as written, whole.
///
/// The list is derived from the durable log — a `tool_call` whose effect class is `write`
/// and whose prepared target is a file, and the `added`/`modified` lists an `exec.run`
/// scan attributed to this turn. Never from the model's prose, and never from the
/// workspace's timestamps: a file another writer touched would otherwise be reviewed as
/// this turn's work.
fn turn_file_material(store: &Store, subject: &ReviewSubject) -> Result<Collected, ReviewError> {
    let turn = subject.identity.turn_id.as_deref().unwrap_or_default();
    let events = store
        .read_recent_events(
            &subject.identity.session_id,
            &subject.identity.branch_id,
            REVIEW_EVENT_SCAN_LIMIT,
        )
        .map_err(|error| ReviewError::Material(format!("reading this turn's records: {error}")))?;
    let scan_complete = events.len() < REVIEW_EVENT_SCAN_LIMIT as usize;
    let mut paths: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();
    for event in &events {
        if event.identity.turn_id.as_deref() != Some(turn) {
            continue;
        }
        match event.category {
            Category::ToolCall => {
                let payload = &event.payload;
                if payload["effectClass"].as_str() != Some("write") {
                    continue;
                }
                if payload["target"]["targetKind"].as_str() != Some("file") {
                    continue;
                }
                if let Some(path) = payload["target"]["normalizedTarget"].as_str() {
                    if !path.trim().is_empty() {
                        paths.insert(path.to_string());
                    }
                }
            }
            Category::ToolResult => {
                for list in ["added", "modified"] {
                    let Some(entries) = payload_entries(&event.payload, list) else {
                        continue;
                    };
                    paths.extend(entries);
                }
            }
            _ => {}
        }
    }
    if paths.is_empty() {
        return Ok(Collected::nothing(format!(
            "no workspace change is recorded for turn {turn}: the workspace is not a git \
             work tree, and no write of this turn names a file"
        )));
    }

    let mut text = String::new();
    text.push_str(&format!(
        "# Material: files turn {turn} wrote, whole content, workspace {}\n",
        pet_kernel::paths::display_path(&subject.workspace_root)
    ));
    let mut files = Vec::new();
    let mut truncated = false;
    let mut notes: Vec<String> = Vec::new();
    if !scan_complete {
        notes.push(format!(
            "the record scan read the most recent {REVIEW_EVENT_SCAN_LIMIT} events and may not \
             reach the start of this turn"
        ));
    }
    for path in &paths {
        let absolute = resolve_path(&subject.workspace_root, path);
        let label = relative_label(&absolute, &subject.workspace_root);
        files.push(label.clone());
        let section = file_section(&label, &absolute, REVIEW_FILE_MAX_BYTES);
        truncated |= section.truncated;
        if let Some(absent) = section.absent {
            notes.push(absent);
        }
        text.push_str(&section.text);
    }
    let (text, cut) = clip(text, REVIEW_MATERIAL_MAX_BYTES);
    if cut {
        truncated = true;
        notes.push(format!(
            "material cut at {REVIEW_MATERIAL_MAX_BYTES} bytes: the reviewer did not see all \
             of it"
        ));
    }
    Ok(Collected {
        source: MaterialSource::TurnFiles,
        text,
        files,
        truncated,
        note: (!notes.is_empty()).then(|| notes.join("; ")),
    })
}

/// `payload[list]` as the entry paths it names (`[{path, sha256, ...}]`).
fn payload_entries(payload: &Value, list: &str) -> Option<Vec<String>> {
    let entries = payload.get("artifacts")?.get(list)?.as_array()?;
    Some(
        entries
            .iter()
            .filter_map(|entry| entry.get("path").and_then(Value::as_str))
            .filter(|path| !path.trim().is_empty())
            .map(|path| path.to_string())
            .collect(),
    )
}

/// One file's section of the material, with what could not be read stated rather than
/// silently missing.
struct FileSection {
    text: String,
    truncated: bool,
    absent: Option<String>,
}

fn file_section(label: &str, absolute: &Path, limit: u64) -> FileSection {
    let header = format!("\n## {label}\n");
    let metadata = match std::fs::metadata(absolute) {
        Ok(metadata) => metadata,
        Err(error) => {
            let reason = if error.kind() == std::io::ErrorKind::NotFound {
                "no longer exists".to_string()
            } else {
                format!("cannot be read: {error}")
            };
            let absent = format!("{label}: {reason}");
            return FileSection {
                text: format!("{header}(this file {reason})\n"),
                truncated: false,
                absent: Some(absent),
            };
        }
    };
    if metadata.len() > limit {
        return FileSection {
            text: format!(
                "{header}({} bytes, larger than the {limit}-byte per-file bound: not read)\n",
                metadata.len()
            ),
            truncated: true,
            absent: None,
        };
    }
    let bytes = match std::fs::read(absolute) {
        Ok(bytes) => bytes,
        Err(error) => {
            return FileSection {
                text: format!("{header}(cannot be read: {error})\n"),
                truncated: false,
                absent: Some(format!("{label}: cannot be read: {error}")),
            };
        }
    };
    match String::from_utf8(bytes) {
        Ok(content) => FileSection {
            text: format!(
                "{header}```\n{content}{}\n```\n",
                if content.ends_with('\n') { "" } else { "\n" }
            ),
            truncated: false,
            absent: None,
        },
        Err(_) => FileSection {
            text: format!("{header}(not UTF-8 text: not read)\n"),
            truncated: false,
            absent: Some(format!("{label}: not UTF-8 text")),
        },
    }
}

/// `path` against the workspace when it is not already absolute.
fn resolve_path(workspace: &Path, path: &str) -> PathBuf {
    let given = Path::new(path);
    if given.is_absolute() {
        given.to_path_buf()
    } else {
        workspace.join(given)
    }
}

/// How a file is named in the material: relative to the workspace when it is inside it.
fn relative_label(path: &Path, workspace: &Path) -> String {
    match path.strip_prefix(workspace) {
        Ok(inside) => inside
            .components()
            .map(|component| component.as_os_str().to_string_lossy().to_string())
            .collect::<Vec<_>>()
            .join("/"),
        Err(_) => pet_kernel::paths::display_path(path),
    }
}

/// Cuts at a character boundary, saying whether anything was cut.
fn clip(text: String, limit: usize) -> (String, bool) {
    if text.len() <= limit {
        return (text, false);
    }
    let mut cut = limit;
    while cut > 0 && !text.is_char_boundary(cut) {
        cut -= 1;
    }
    let mut clipped = text[..cut].to_string();
    clipped.push_str(&format!("\n[material truncated at {cut} bytes]\n"));
    (clipped, true)
}

/// The paths a unified diff names, from its `diff --git a/<path> b/<path>` lines.
fn diff_files(diff: &str) -> Vec<String> {
    let mut files = Vec::new();
    for line in diff.lines() {
        let Some(rest) = line.strip_prefix("diff --git ") else {
            continue;
        };
        // The `b/` side is the path the file has after the change; a deleted file keeps
        // the same name on both sides, so taking `b/` names it too.
        let Some((_, right)) = rest.split_once(" b/") else {
            continue;
        };
        if !right.trim().is_empty() && !files.iter().any(|seen| seen == right) {
            files.push(right.trim().to_string());
        }
    }
    files
}

// ---------------------------------------------------------------------------
// `git`, bounded
// ---------------------------------------------------------------------------

/// What one `git` invocation answered.
enum GitRun {
    /// It ran and exited zero; this is its stdout.
    Out(String),
    /// It ran and exited non-zero. `rev-parse` says this about a workspace that is not a
    /// repository, so it is an answer, not an error.
    Failed,
    /// It could not be started at all.
    Unavailable(String),
}

/// Runs `git` in `workspace` and returns its stdout. A non-zero exit is an error.
fn git(workspace: &Path, args: &[&str]) -> Result<String, ReviewError> {
    match git_optional(workspace, args)? {
        GitRun::Out(stdout) => Ok(stdout),
        GitRun::Failed => Err(ReviewError::Material(format!(
            "git {} failed in {}",
            args.join(" "),
            pet_kernel::paths::display_path(workspace)
        ))),
        GitRun::Unavailable(detail) => Err(ReviewError::Material(format!(
            "git {} could not be started: {detail}",
            args.join(" ")
        ))),
    }
}

/// Runs `git` in `workspace` and reports which of the three things happened.
fn git_optional(workspace: &Path, args: &[&str]) -> Result<GitRun, ReviewError> {
    let mut command = Command::new(pet_kernel::paths::native_path("git"));
    command
        .args(args)
        .current_dir(workspace)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        // Nothing here is asked of a person, and a prompt would hang the review.
        .stderr(Stdio::null());
    // Credential-shaped variables are not handed to a child this process starts, the same
    // rule every other child in this build follows.
    command.env_clear();
    for (name, value) in pet_kernel::exec_env::exec_environment() {
        command.env(name, value);
    }
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(error) => return Ok(GitRun::Unavailable(error.to_string())),
    };
    let mut stdout = match child.stdout.take() {
        Some(stdout) => stdout,
        None => {
            return Err(ReviewError::Material(
                "git produced no stdout pipe".to_string(),
            ));
        }
    };
    // Drained on its own thread: a diff larger than the pipe buffer would otherwise have
    // the child blocked on a write this thread is waiting on the exit of.
    let reader = std::thread::spawn(move || {
        let mut buffer = Vec::new();
        let mut chunk = [0u8; 8 * 1024];
        loop {
            match stdout.read(&mut chunk) {
                Ok(0) => break,
                Ok(read) => buffer.extend_from_slice(&chunk[..read]),
                Err(_) => break,
            }
        }
        buffer
    });
    let deadline = Instant::now() + Duration::from_millis(REVIEW_GIT_TIMEOUT_MS);
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => {}
            Err(error) => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = reader.join();
                return Err(ReviewError::Material(format!(
                    "git could not be waited on: {error}"
                )));
            }
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            let _ = reader.join();
            return Err(ReviewError::Material(format!(
                "git {} ran past {REVIEW_GIT_TIMEOUT_MS} ms and was killed",
                args.join(" ")
            )));
        }
        std::thread::sleep(Duration::from_millis(5));
    };
    let bytes = reader
        .join()
        .map_err(|_| ReviewError::Material("the git output reader died".to_string()))?;
    if !status.success() {
        return Ok(GitRun::Failed);
    }
    Ok(GitRun::Out(String::from_utf8_lossy(&bytes).into_owned()))
}

/// The opaque part of a turn id, for the ids this module mints.
fn turn_suffix(turn_id: &str) -> String {
    turn_id
        .split_once(':')
        .map(|(_, rest)| rest.to_string())
        .unwrap_or_else(|| turn_id.to_string())
}
