//! The four ports the loop drives, and nothing else.
//!
//! `pet-loop` owns ordering and persistence; providers stream tokens, tools touch
//! the world, the permission engine answers, the verifier produces independent
//! evidence. All four are traits here so the loop cannot grow a direct dependency
//! on any adapter (architecture rule 2, enforced by the xtask dependency gate).

use std::collections::BTreeMap;
use std::future::Future;
use std::path::PathBuf;
use std::pin::Pin;
use std::sync::Arc;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::cancel::CancelToken;
// The provider finish reason and the durable `model_message.finishReason` are the
// same enum; re-exported here so adapters depend on one name.
pub use crate::event::FinishReason;
use crate::event::{
    ApprovalBlock, Decision, DecisionReason, EffectClass, ErrorClass, Outcome, RiskLevel,
    RuleSource, TargetBinding, ToolTarget, Verdict, VerifierIndependence,
};
use crate::ids::Identity;

pub type BoxFut<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// Request-scoped prompt accounting shared by the runner and HTTP transport.
#[derive(Clone)]
pub struct AttemptLedger {
    base_prompt: u64,
    prompt_limit: u64,
    state: Arc<std::sync::Mutex<AttemptLedgerState>>,
}

#[derive(Default)]
struct AttemptLedgerState {
    delta: i64,
    transport_entered: bool,
    invocation_started: bool,
    sent: Vec<SentAttempt>,
    observed: Option<Usage>,
}

#[derive(Clone, PartialEq, Eq)]
pub struct SentAttempt {
    pub prompt_tokens: u64,
    pub delta: i64,
    pub failure_stage: Option<ProviderErrorStage>,
}

tokio::task_local! {
    pub static ATTEMPT_LEDGER: AttemptLedger;
    static DISPATCH_AUTHORITY: Box<dyn Fn() -> Result<(), Box<ProviderError>> + Send + Sync>;
}

/// Authorize one physical dispatch. Standalone providers have no Harness pool.
pub fn authorize_model_dispatch() -> Result<(), Box<ProviderError>> {
    DISPATCH_AUTHORITY
        .try_with(|authorize| authorize())
        .unwrap_or(Ok(()))
}

/// Bind a caller's pool to the serial provider future. Legacy scripted/in-process
/// providers declare one invocation as their dispatch and claim it here.
pub async fn with_model_dispatch_authority<'a, T>(
    accounting: DispatchAccounting,
    cancel: CancelToken,
    attempts_remaining: u32,
    authorize: impl Fn() -> Result<(), Box<ProviderError>> + Send + Sync + 'static,
    dispatch: impl FnOnce() -> BoxFut<'a, Result<T, ProviderError>>,
) -> Result<T, ProviderError> {
    if cancel.is_cancelled() {
        return Err(ProviderError::cancelled());
    }
    if attempts_remaining == 0 {
        return Err(ProviderError::new(
            ProviderErrorClass::RequestRejected,
            "no model attempt allowed",
        ));
    }
    match accounting {
        DispatchAccounting::SingleInvocation => {
            authorize().map_err(|error| *error)?;
            let _ = ATTEMPT_LEDGER.try_with(|ledger| {
                ledger.state.lock().unwrap().invocation_started = true;
            });
            dispatch().await
        }
        DispatchAccounting::PerDispatch => {
            DISPATCH_AUTHORITY
                .scope(Box::new(authorize), async { dispatch().await })
                .await
        }
    }
}

impl AttemptLedger {
    pub fn new(base_prompt: u64, prompt_limit: u64) -> Self {
        Self {
            base_prompt,
            prompt_limit,
            state: Arc::default(),
        }
    }

    pub fn stage_delta(delta: i64) {
        let _ = ATTEMPT_LEDGER.try_with(|ledger| ledger.state.lock().unwrap().delta = delta);
    }

    pub fn enter_transport(&self) {
        self.state.lock().unwrap().transport_entered = true;
    }

    pub fn transport_entered(&self) -> bool {
        self.state.lock().unwrap().transport_entered
    }

    pub fn invocation_started(&self) -> bool {
        self.state.lock().unwrap().invocation_started
    }

    pub fn take_prepared(&self) -> Result<SentAttempt, ProviderError> {
        let delta = std::mem::take(&mut self.state.lock().unwrap().delta);
        let prompt_tokens = self.base_prompt.saturating_add_signed(delta);
        if prompt_tokens > self.prompt_limit {
            return Err(ProviderError::new(
                ProviderErrorClass::RequestRejected,
                format!(
                    "the refreshed prompt is about {prompt_tokens} tokens, above the recovery limit of {}; nothing was sent",
                    self.prompt_limit,
                ),
            ));
        }
        Ok(SentAttempt {
            prompt_tokens,
            delta,
            failure_stage: None,
        })
    }

    pub fn record_send(&self, attempt: SentAttempt) {
        let mut state = self.state.lock().unwrap();
        state.observed = None;
        state.sent.push(attempt);
    }

    pub fn record_failure(&self, stage: ProviderErrorStage) {
        if let Some(attempt) = self.state.lock().unwrap().sent.last_mut() {
            attempt.failure_stage = Some(stage);
        }
    }

    pub fn observe_usage(&self, usage: &Usage) {
        let mut state = self.state.lock().unwrap();
        if (state.invocation_started || !state.sent.is_empty()) && usage.is_measured() {
            state.observed = Some(usage.clone());
        }
    }

    pub fn observed_usage(&self) -> Option<Usage> {
        self.state.lock().unwrap().observed.clone()
    }

    pub fn sent(&self) -> Vec<SentAttempt> {
        self.state.lock().unwrap().sent.clone()
    }
}

// ---------------------------------------------------------------------------
// Acceptance (G1-1)
// ---------------------------------------------------------------------------

/// `$defs.acceptanceReceipt` — the wire shape, plus the turn that took the submission.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AcceptanceReceipt {
    pub receipt_id: String,
    pub accepted_sequence: u64,
    pub accepted_at: String,
    pub payload_digest: String,
    pub status: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub result_ref: Option<String>,
    /// The turn this submission became, when a turn has taken it.
    ///
    /// Acceptance and ownership are two different facts: the receipt is written
    /// before `start_turn`, and a submission refused in between has no turn. The
    /// field is optional for exactly that reason — a client that gets no turn id
    /// must not invent one (D1.5-3: the client reported the previous turn's
    /// terminal as its own because it had no way to name the turn it had just
    /// started).
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub turn_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub delivery_status: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub plan_revision: Option<serde_json::Value>,
}

pub const RECEIPT_STATUS_ACCEPTED: &str = "accepted";
pub const RECEIPT_STATUS_ADMITTED: &str = "admitted";

impl AcceptanceReceipt {
    pub fn is_valid(&self) -> bool {
        crate::ids::is_namespaced_id(&self.receipt_id)
            && self.accepted_sequence >= 1
            && crate::canonical::is_digest(&self.payload_digest)
            && self.status == RECEIPT_STATUS_ACCEPTED
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum AcceptOutcome {
    /// First time this dedup key was seen: a receipt was persisted and returned.
    New(AcceptanceReceipt),
    /// Same key, same payload digest: the original receipt, no new record.
    Duplicate(AcceptanceReceipt),
    /// Same key, different payload digest: the original record is untouched.
    Conflict {
        dedup_key: crate::ids::DedupKey,
        stored_digest: String,
        offered_digest: String,
        receipt: AcceptanceReceipt,
    },
}

impl AcceptOutcome {
    pub fn receipt(&self) -> &AcceptanceReceipt {
        match self {
            AcceptOutcome::New(receipt)
            | AcceptOutcome::Duplicate(receipt)
            | AcceptOutcome::Conflict { receipt, .. } => receipt,
        }
    }

    pub fn duplicate_of(&self) -> Option<String> {
        match self {
            AcceptOutcome::Duplicate(receipt) => Some(receipt.receipt_id.clone()),
            _ => None,
        }
    }
}

// ---------------------------------------------------------------------------
// Provider port
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Role {
    System,
    User,
    Assistant,
    Tool,
}

/// One tool call the assistant asked for, as the model emitted it.
///
/// `id` is the pairing key: the tool result that answers this call carries the
/// same id, which is what a Chat Completions endpoint requires to accept the
/// second round at all.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WireToolCall {
    pub id: String,
    /// The tool's *internal* name. The provider adapter maps it to the wire
    /// spelling on the way out and back on the way in.
    pub name: String,
    /// JSON text of the arguments, exactly as the model produced them.
    pub arguments: String,
}

/// One image that travels as a **real image part** on the provider wire.
///
/// Four facts, and every one of them is load-bearing:
///
/// * `mime` — what the data URL declares, decided from the file's own magic bytes, never
///   from an extension or a caller's claim;
/// * `sha256` — the digest of the bytes below, so a reader can tell that what was sent is
///   the file the submission named;
/// * `source` — where the bytes came from, workspace-relative, which is the provenance the
///   model and the audit both need (it is also how a tool can re-read the file);
/// * `data_base64` — the bytes, exactly as the wire carries them.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImagePart {
    pub mime: String,
    pub sha256: String,
    pub source: String,
    /// How many bytes travel: the file's own byte count when the picture fit, and the copy's
    /// when it had to be scaled to fit. Never the base64 length, and never the file's size
    /// beside a copy's bytes — `ToolMediaFact::bytes` and `ImageReencode::sourceBytes` are
    /// where the file's own size is recorded.
    pub bytes: u64,
    pub data_base64: String,
}

/// Where a tool attaches the media facts it produced to its own answer.
pub const TOOL_MEDIA_KEY: &str = "media";
pub const UNCHANGED_READ_KEY: &str = "unchangedRead";

/// The copy an image part carries is **not** the file's own bytes, and this says how it was
/// made.
///
/// Its presence is the statement — there is no `converted: true` sitting beside it to fall out
/// of step — and it carries the numbers a reader needs to judge the copy without the picture:
/// what the file was, what the copy is, and the quality step that made the copy lossy if one
/// was taken. A file under every budget has no `reencode` at all, which is how "nothing was
/// converted" stays a fact rather than an inference.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImageReencode {
    /// The file's own media type. `mime` on the fact or report is the copy's.
    pub source_mime: String,
    /// The file's own byte count and digest, so the original stays identifiable.
    pub source_bytes: u64,
    pub source_sha256: String,
    /// The file's own pixel size, after any EXIF orientation.
    pub source_width: u32,
    pub source_height: u32,
    /// The pixel size of the copy that travels.
    pub sent_width: u32,
    pub sent_height: u32,
    /// The JPEG quality the copy was encoded at, when the copy is a JPEG: the only lossy step
    /// this harness takes, and a number a reader is entitled to.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub jpeg_quality: Option<u8>,
    /// Whether a transparent pixel was flattened onto white — the one thing a JPEG copy
    /// cannot keep, said out loud instead of discovered as a white background.
    pub alpha_flattened: bool,
}

/// A file a tool read whose content is media, not text (B12/F14).
///
/// The distinction this record exists to keep is between **the file** and **the bytes that
/// can travel**: a tool reads a file, and whether those bytes reach the model as an image
/// part is a decision the loop takes against the model's declared capability. So the file's
/// own digest and the digest of what an image part would carry are two fields — equal for a
/// format the wire takes as-is, and only one of them present when nothing can be sent.
///
/// `reason` and `vision_basis` are what stop a downgrade from being read as a success: a
/// model that never received the picture must not be able to conclude it saw one, and an
/// answer produced by anything other than a real image part says so in its own field.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolMediaFact {
    /// `image` today; a second kind would add its own value, never reuse this one.
    pub kind: String,
    /// Where the bytes came from: the path the tool resolved and normalized, which is what
    /// an audit has to be able to find again. It is a path, not an identity — the digest
    /// below is what actually binds the fact to bytes.
    pub source: String,
    /// Decided from the bytes themselves, never from the file name.
    pub mime: String,
    /// The digest of the file as the tool read it.
    pub sha256: String,
    /// How many bytes that file holds.
    pub bytes: u64,
    /// The digest of the bytes an image part would carry. Separately recorded even when it
    /// equals `sha256`: "no conversion happened" is a fact to state, not to infer.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub wire_sha256: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub wire_bytes: Option<u64>,
    /// The bytes themselves, base64. Never persisted: `details` stop at the record boundary.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub data_base64: Option<String>,
    /// Why no image part can be built from this file, when none can.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub reason: Option<String>,
    /// The pixel size of the bytes `wireSha256` is the digest of, when it is known. The file's
    /// own size is a different fact: it is what `details.dimensions` states on a read, and on
    /// a submission it is what the sender declared.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub wire_width: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub wire_height: Option<u32>,
    /// Present exactly when the bytes that travel are not the file's own bytes. `None` means
    /// the image part carries the file as it was read.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub reencode: Option<ImageReencode>,
    /// `native_image` when a real image part can carry the bytes; `none` when it cannot.
    /// A text-only fallback (OCR or a description) is a third value that does not exist
    /// yet — and must not be reported as `native_image` on the day it does.
    pub vision_basis: String,
}

/// A real image part can carry these bytes.
pub const VISION_BASIS_NATIVE: &str = "native_image";

/// Nothing visual reaches the model.
pub const VISION_BASIS_NONE: &str = "none";

impl ToolMediaFact {
    /// The same fact as a durable record: both digests, no bytes.
    ///
    /// The base64 payload exists so an image part can be built in the process that read the
    /// file. An event log is not a second copy of an image — the blob store already has the
    /// bytes, and a picture in `tool_result` would be re-read by every replay, every
    /// projection and every backup. What is kept is what a reader can check afterwards:
    /// which file, which mime, and the two digests.
    pub fn durable(&self) -> ToolMediaFact {
        let mut record = self.clone();
        record.data_base64 = None;
        record
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ChatMessage {
    pub role: Role,
    pub text: String,
    /// Real image parts, in the order the submission named them.
    ///
    /// Empty on every message that has no image, and skipped when empty so a text-only
    /// history keeps producing the same bytes (and therefore the same cache epoch) it
    /// produced before this field existed.
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub images: Vec<ImagePart>,
    /// Non-empty only on an assistant message that asked for tools.
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub tool_calls: Vec<WireToolCall>,
    /// Non-empty only on a tool message: the call this message answers.
    #[serde(skip_serializing_if = "String::is_empty", default)]
    pub tool_call_id: String,
    /// The assistant message's own reasoning, when the endpoint produced any.
    ///
    /// A thinking model that is asked to continue after a tool call expects this
    /// back verbatim; dropping it makes the endpoint refuse the second round.
    #[serde(skip_serializing_if = "String::is_empty", default)]
    pub reasoning: String,
}

impl ChatMessage {
    pub fn new(role: Role, text: impl Into<String>) -> ChatMessage {
        ChatMessage {
            role,
            text: text.into(),
            tool_calls: Vec::new(),
            tool_call_id: String::new(),
            reasoning: String::new(),
            images: Vec::new(),
        }
    }

    pub fn with_images(mut self, images: Vec<ImagePart>) -> ChatMessage {
        self.images = images;
        self
    }

    pub fn with_tool_calls(mut self, calls: Vec<WireToolCall>) -> ChatMessage {
        self.tool_calls = calls;
        self
    }

    pub fn answering(mut self, call_id: impl Into<String>) -> ChatMessage {
        self.tool_call_id = call_id.into();
        self
    }

    pub fn with_reasoning(mut self, reasoning: impl Into<String>) -> ChatMessage {
        self.reasoning = reasoning.into();
        self
    }
}

/// The largest limit a JS client can carry without rounding (`2^53 - 1`).
pub const MAX_MODEL_LIMIT: u64 = 9_007_199_254_740_991;

/// The two limits a model declares: its context window and the most one answer
/// may hold.
///
/// Both are facts about the model, so there is no default value and no `Default`
/// impl: a caller that has not been told them has not been told them, and the
/// honest answer is a refusal that names what is missing (see
/// `pet_providers::limits`). Every value that reaches a request, a context
/// budget or a compaction threshold is derived from these two numbers.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelLimits {
    pub context_window: u64,
    pub max_output_tokens: u64,
}

impl ModelLimits {
    /// Validates a declaration. Nothing here is a fallback: a declaration that
    /// cannot be used is refused with the numbers and the reason.
    pub fn declared(context_window: u64, max_output_tokens: u64) -> Result<ModelLimits, String> {
        if context_window == 0 {
            return Err("the context window must be a positive number of tokens".to_string());
        }
        if max_output_tokens == 0 {
            return Err("the max output tokens must be a positive number of tokens".to_string());
        }
        if context_window > MAX_MODEL_LIMIT || max_output_tokens > MAX_MODEL_LIMIT {
            return Err(format!(
                "model limits must fit in a safe JSON integer (at most {MAX_MODEL_LIMIT}); \
                 got contextWindow={context_window}, maxOutputTokens={max_output_tokens}"
            ));
        }
        if max_output_tokens > context_window {
            return Err(format!(
                "maxOutputTokens ({max_output_tokens}) cannot exceed the context window \
                 ({context_window}): one answer is part of the same window"
            ));
        }
        Ok(ModelLimits {
            context_window,
            max_output_tokens,
        })
    }
}

/// What one source says about one capability of a model.
///
/// Three values, and the third is not "true with a shrug": `Unknown` means no source
/// declared the fact, so a caller must decide from the *cost of being wrong* instead of
/// assuming support. Upstream carries the same idea as a sentinel
/// (`kimi-code-latest` `.../llm-adapter/contract/capability.ts` `UNKNOWN_CAPABILITY` +
/// `isUnknownCapability`), ported here as an ordinary enum member so it cannot be
/// forgotten in an `if capability { … }`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CapabilityState {
    /// A source declared the model does this.
    Supported,
    /// A source declared the model does **not** do this.
    Unsupported,
    /// No source declared it. Not a yes, not a no.
    #[default]
    Unknown,
}

impl CapabilityState {
    pub fn is_supported(self) -> bool {
        matches!(self, CapabilityState::Supported)
    }

    /// Whether any source spoke about this capability at all.
    pub fn is_declared(self) -> bool {
        !matches!(self, CapabilityState::Unknown)
    }

    pub fn as_str(self) -> &'static str {
        match self {
            CapabilityState::Supported => "supported",
            CapabilityState::Unsupported => "unsupported",
            CapabilityState::Unknown => "unknown",
        }
    }

    /// Reads the spellings an operator or a provider listing may use.
    ///
    /// `None` for anything that is not one of them: an unreadable declaration is refused
    /// by the caller with the value named, never rounded to "yes" or "no".
    pub fn parse(text: &str) -> Option<CapabilityState> {
        match text.trim().to_ascii_lowercase().as_str() {
            "supported" | "support" | "true" | "yes" | "on" | "enabled" => {
                Some(CapabilityState::Supported)
            }
            "unsupported" | "false" | "no" | "off" | "disabled" | "none" => {
                Some(CapabilityState::Unsupported)
            }
            "unknown" | "undeclared" | "auto" | "null" => Some(CapabilityState::Unknown),
            _ => None,
        }
    }
}

/// The capability facts a turn's wire decisions rest on.
///
/// The window is **not** a second declaration: it is the same number
/// [`ModelLimits`] carries, and the only way to build this value is to hand those limits
/// over. A capabilities object that could disagree with the window is exactly the second
/// authority this harness refuses to have.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelCapabilities {
    /// `vision` / `image_in`: can the model accept image parts at all?
    pub image_input: CapabilityState,
    pub tool_calling: CapabilityState,
    pub thinking: CapabilityState,
    pub context_window: u64,
    pub max_output_tokens: u64,
}

impl ModelCapabilities {
    /// The facts a turn works from: the declared limits plus the three capability states.
    pub fn declared(
        limits: ModelLimits,
        image_input: CapabilityState,
        tool_calling: CapabilityState,
        thinking: CapabilityState,
    ) -> ModelCapabilities {
        ModelCapabilities {
            image_input,
            tool_calling,
            thinking,
            context_window: limits.context_window,
            max_output_tokens: limits.max_output_tokens,
        }
    }

    /// Limits with nothing said about the three capabilities: every one is `Unknown`.
    pub fn from_limits(limits: ModelLimits) -> ModelCapabilities {
        ModelCapabilities::declared(
            limits,
            CapabilityState::Unknown,
            CapabilityState::Unknown,
            CapabilityState::Unknown,
        )
    }

    /// True only when a source *declared* image input. Unknown is not a yes: an image
    /// the model never saw, described as seen, is the silent loss this rule prevents.
    pub fn image_input_allowed(&self) -> bool {
        self.image_input.is_supported()
    }

    /// Tools are offered unless a source declared the model cannot call them.
    ///
    /// The asymmetry with [`ModelCapabilities::image_input_allowed`] is deliberate and
    /// documented: an image guessed-into-support is user content lost in silence, while a
    /// tool declaration a model ignores is visible in its own answer (`finish_reason`
    /// never becomes `tool_use`). Withholding tools from every undeclared model would turn
    /// "not guessing" into "nothing works".
    pub fn tools_allowed(&self) -> bool {
        !matches!(self.tool_calling, CapabilityState::Unsupported)
    }

    /// Reasoning is requested unless a source declared the model cannot think.
    /// Undeclared keeps the pre-existing request unchanged.
    pub fn reasoning_allowed(&self) -> bool {
        !matches!(self.thinking, CapabilityState::Unsupported)
    }

    /// The capabilities nothing declared, in a stable order, for the operator's line.
    pub fn undeclared(&self) -> Vec<&'static str> {
        [
            ("image_input", self.image_input),
            ("tool_calling", self.tool_calling),
            ("thinking", self.thinking),
        ]
        .into_iter()
        .filter(|(_, state)| !state.is_declared())
        .map(|(name, _)| name)
        .collect()
    }

    /// One line for stderr/logs: what is declared, and what is not.
    pub fn describe(&self) -> String {
        let undeclared = self.undeclared();
        let missing = if undeclared.is_empty() {
            String::new()
        } else {
            format!(" (undeclared: {})", undeclared.join(", "))
        };
        format!(
            "imageInput {} toolCalling {} thinking {}{missing}",
            self.image_input.as_str(),
            self.tool_calling.as_str(),
            self.thinking.as_str()
        )
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolDeclaration {
    pub name: String,
    pub description: String,
    pub parameters: Value,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProviderRequest {
    pub request_id: String,
    pub provider_id: String,
    pub model_id: String,
    pub messages: Vec<ChatMessage>,
    pub tools: Vec<ToolDeclaration>,
    pub max_tokens: u64,
    pub reasoning_enabled: bool,
    /// The most HTTP attempts this request may spend on the wire (H0-A10).
    ///
    /// `u32::MAX` means the caller set no ceiling: the adapter's own retry policy is
    /// then the bound, which is what every caller except the turn loop wants. The
    /// loop passes what is left of the user's `maxModelRequests`, so a retry inside an
    /// adapter costs the budget it actually spends.
    #[serde(default = "unbounded_attempts")]
    pub attempts_remaining: u32,
    /// The wall clock this request has, from the first byte sent to the last byte
    /// received (H0-A11).
    ///
    /// An adapter counts it against its own retries and backoff waits, so a stalled
    /// endpoint or a retry storm cannot outlive the turn's own bound. `None` means the
    /// caller set none and the adapter's configured request timeout is the only bound.
    #[serde(default)]
    pub deadline_ms: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolCallDraft {
    /// Provider-assigned call index/id, used only to pair deltas within a turn.
    pub call_index: u32,
    pub tool_name: String,
    pub arguments: Value,
}

/// `attempts_remaining`'s deserialization default: a request recorded without the
/// field was made by a caller that had no ceiling to state, and reading it back must
/// not turn into "no attempt allowed".
fn unbounded_attempts() -> u32 {
    u32::MAX
}

/// Where a `Usage` value came from. This is a closed set on purpose: a token
/// *estimate* is not a member, so an estimate can never travel through the usage
/// channel (`contracts/context.md` rule T3).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UsageSource {
    /// No provider report reached this request. The numbers are 0 because they are
    /// unknown, not because nothing was spent.
    #[default]
    ProviderMissing,
    /// A whole usage object came back with the response body.
    ProviderReported,
    /// The usage object arrived as the stream's final event.
    ProviderStreamFinal,
}

/// Why no provider report exists. The three cases are the ones the contract
/// registers (`$defs.usageMissing.reason`); a caller that has a different story to
/// tell must add it to the contract rather than invent a string here.
pub const USAGE_MISSING_PROVIDER_DID_NOT_REPORT: &str = "provider_did_not_report";
pub const USAGE_MISSING_HTTP_ERROR_NO_BODY: &str = "http_error_no_body";
pub const USAGE_MISSING_CANCELLED: &str = "cancelled_before_first_usage";

/// The explicit absence of a measurement. Carrying this instead of a zero is what
/// makes "the provider said nothing" a fact a report can state.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UsageMissing {
    pub reason: String,
}

/// One request's usage, as the provider reported it.
///
/// Accounting basis is always the *full* input (`input_tokens` is the provider's
/// whole prompt, cached tokens included as a subset), because a cache hit is a
/// billing discount and an observation, not a smaller input.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Usage {
    /// Full input the provider charged for, cached part included.
    pub input_tokens: u64,
    pub output_tokens: u64,
    /// The part of `input_tokens` the provider reported as a cache hit.
    ///
    /// `None` means "the provider said nothing about caching". It is not 0: a
    /// missing cache observation must not turn into a 0 % hit rate.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub cached_input_tokens: Option<u64>,
    /// Tokens the provider wrote into its prompt cache, when it reports that.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub cache_write_tokens: Option<u64>,
    /// The part of `output_tokens` spent on reasoning, when the provider says.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub reasoning_tokens: Option<u64>,
    #[serde(default)]
    pub source: UsageSource,
    /// Set exactly when `source` is `ProviderMissing`.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub missing: Option<UsageMissing>,
    /// The provider's own usage object, verbatim, so a report can re-derive what
    /// this build does not parse (hit rates, vendor-specific detail).
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub raw: Option<Value>,
}

impl Usage {
    /// A usage the provider actually reported.
    pub fn reported(input_tokens: u64, output_tokens: u64) -> Usage {
        Usage {
            input_tokens,
            output_tokens,
            cached_input_tokens: None,
            cache_write_tokens: None,
            reasoning_tokens: None,
            source: UsageSource::ProviderReported,
            missing: None,
            raw: None,
        }
    }

    /// The absence of a report, with the reason it is absent.
    pub fn missing(reason: &str) -> Usage {
        Usage {
            source: UsageSource::ProviderMissing,
            missing: Some(UsageMissing {
                reason: reason.to_string(),
            }),
            ..Usage::reported(0, 0)
        }
    }

    pub fn with_cached(mut self, cached_input_tokens: Option<u64>) -> Usage {
        self.cached_input_tokens = cached_input_tokens;
        self
    }

    pub fn with_cache_write(mut self, cache_write_tokens: Option<u64>) -> Usage {
        self.cache_write_tokens = cache_write_tokens;
        self
    }

    pub fn with_reasoning(mut self, reasoning_tokens: Option<u64>) -> Usage {
        self.reasoning_tokens = reasoning_tokens;
        self
    }

    pub fn with_source(mut self, source: UsageSource) -> Usage {
        self.source = source;
        self
    }

    pub fn with_raw(mut self, raw: Value) -> Usage {
        self.raw = Some(raw);
        self
    }

    /// Whether a provider report exists at all.
    pub fn is_measured(&self) -> bool {
        matches!(
            self.source,
            UsageSource::ProviderReported | UsageSource::ProviderStreamFinal
        ) && self.missing.is_none()
    }

    /// The provider's own total, or `None` when there is no report to total.
    pub fn measured_total(&self) -> Option<u64> {
        if self.is_measured() {
            Some(self.input_tokens + self.output_tokens)
        } else {
            None
        }
    }

    pub fn cache_detail_reported(&self) -> bool {
        self.cached_input_tokens.is_some()
    }

    /// Cached share of the full input — `None` when either side is unknown, and
    /// never a 0 for an unreported cache.
    pub fn hit_rate(&self) -> Option<f64> {
        match (self.cached_input_tokens, self.input_tokens) {
            (Some(cached), input) if input > 0 => Some(cached as f64 / input as f64),
            _ => None,
        }
    }

    /// The sum this type has always meant, kept for callers that only have a
    /// `Usage`: unknown usage totals 0, so prefer [`Usage::measured_total`] where
    /// "absent" and "zero" must stay distinguishable.
    pub fn total(&self) -> u64 {
        self.input_tokens + self.output_tokens
    }
}

/// `Usage::default()` is the *missing* observation: a caller who has not been told
/// anything has not been told zero.
impl Default for Usage {
    fn default() -> Usage {
        Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT)
    }
}

/// Streaming callbacks. A provider calls these as deltas arrive; the loop turns
/// them into transport display frames (never events) and into the durable
/// `model_message` that is written after the stream completes.
pub trait ProviderSink: Send {
    fn on_text(&mut self, delta: &str);
    fn on_reasoning(&mut self, delta: &str);
    fn on_tool_call(&mut self, draft: ToolCallDraft);
    fn on_usage(&mut self, usage: Usage);

    /// One **valid chunk** at the framing layer: a complete event payload was
    /// dispatched, regardless of whether it produced a delta this sink records.
    ///
    /// This exists for the loop's stream-idle watchdog, and its definition of
    /// "valid" is deliberately narrow — decided where the bytes are framed, the
    /// only place that can tell a heartbeat from an answer. Keep-alive blank
    /// lines, `:` comments and `event:`/`id:`/`retry:` lines do **not** count:
    /// they are the transport saying "still here", not the model saying
    /// anything, and a proxy that heartbeats faithfully in front of a dead
    /// upstream is exactly the stuck shape the watchdog exists to catch.
    /// Counting them would blind it; slow models are protected by the
    /// watchdog's per-phase thresholds instead. A payload that never parses is
    /// not a valid chunk either — the stream's own refusal path already owns
    /// that fact.
    ///
    /// Default no-op: a sink that only consumes deltas (a parser test, a
    /// scripted provider's recording) has no watchdog to feed, and an adapter
    /// that never calls this degrades the watchdog to delta-level observation
    /// rather than breaking anything.
    fn on_wire_event(&mut self) {}

    /// Incomplete tool calls the adapter discarded under an output-limit finish
    /// before any `on_tool_call` fired. Only a count of discarded work, never the
    /// partial calls themselves — the loop must neither execute them nor treat a
    /// length reply with discarded work as pure prose. Default no-op.
    fn on_pruned_tool_calls(&mut self, _count: usize) {}
}

/// A sink that records everything; providers in tests use it directly.
#[derive(Default)]
pub struct RecordingSink {
    pub text: String,
    pub reasoning: String,
    pub tool_calls: Vec<ToolCallDraft>,
    pub usage: Usage,
    /// How many valid chunks the framing layer reported. Kept as a count rather
    /// than folded into the text: a heartbeat is meant to be invisible here,
    /// and only a separate number can prove that.
    pub wire_events: u64,
}

impl ProviderSink for RecordingSink {
    fn on_text(&mut self, delta: &str) {
        self.text.push_str(delta);
    }

    fn on_reasoning(&mut self, delta: &str) {
        self.reasoning.push_str(delta);
    }

    fn on_tool_call(&mut self, draft: ToolCallDraft) {
        self.tool_calls.push(draft);
    }

    fn on_usage(&mut self, usage: Usage) {
        self.usage = usage;
    }

    fn on_wire_event(&mut self) {
        self.wire_events += 1;
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct ProviderOutcome {
    pub finish_reason: FinishReason,
    pub usage: Usage,
    pub text: String,
    pub reasoning: String,
    pub tool_calls: Vec<ToolCallDraft>,
    /// How many HTTP attempts this request spent before it answered (H0-A10).
    ///
    /// A retry inside an adapter is a real request on the wire, and the caller's
    /// request budget is spent by real requests. 0 means the provider did not say;
    /// the loop then books one, which is what a provider that never retries costs.
    pub attempts: u32,
}

/// What the shared parent request pool looked like when it refused dispatch.
///
/// Carried on [`ProviderError::parent_budget`] across the harness→loop boundary so the
/// loop can write a real `budget_snapshot` for an explicit-budget exhaustion instead of
/// treating every pool refusal as a `failed` turn with no budget reading. A default turn
/// has an unbounded pool and never fills this in.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ParentBudgetFacts {
    pub owner: String,
    /// The explicit work-request ceiling the caller stated, when the pool is finite.
    pub work_request_limit: Option<u64>,
    /// The pool's total ceiling, including the parent's one wrap-up slot.
    pub pool_request_limit: Option<u64>,
    pub parent_spent: u64,
    pub child_spent: u64,
    pub child_reserved: u64,
    pub spent_by_child: BTreeMap<String, u64>,
    pub reserved_by_child: BTreeMap<String, u64>,
    pub parent_wrap_up: bool,
    pub pending_children: u64,
    pub queued_children: u64,
    pub requested: u64,
    pub available: u64,
    pub accounting_overflow: bool,
}

impl ParentBudgetFacts {
    /// Whether a finite request ceiling was stated (the only pool bound this build creates).
    pub fn explicit_request_budget(&self) -> bool {
        self.work_request_limit.is_some()
    }

    /// True only when a real request ceiling was exhausted; accounting overflow is a
    /// representational failure, not budget exhaustion.
    pub fn exhausted(&self) -> bool {
        !self.accounting_overflow && self.available == 0
    }

    /// Work requests committed against the explicit limit: parent + children spent and
    /// reserved, excluding the one wrap-up slot.
    pub fn work_used(&self) -> u64 {
        self.parent_spent
            .saturating_add(self.child_spent)
            .saturating_add(self.child_reserved)
            .saturating_sub(u64::from(self.parent_wrap_up))
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct ProviderError {
    pub class: ProviderErrorClass,
    pub message: String,
    /// The step of the attempt this failure came from (H0-A20).
    ///
    /// `None` for an error that never reached the wire (a cancellation, a request the
    /// adapter refused to build) and for a provider that does not report stages. It is
    /// what makes "the provider returned no body" a statement only the header and
    /// timeout stages are allowed to make.
    pub stage: Option<ProviderErrorStage>,
    /// The usage this attempt had **already observed** when it failed (H0-A20).
    ///
    /// A stream that reported 11 input tokens and then broke is not a request of
    /// unknown cost. The loop books this instead of a zero-plus-excuse.
    pub observed_usage: Option<Box<Usage>>,
    /// How many HTTP attempts this request spent before giving up (H0-A10). 0 means
    /// the provider did not say.
    pub attempts: u32,
    /// The **caller's** own deadline fired, as opposed to the endpoint timing out
    /// (H0-A11).
    ///
    /// The two are different facts: a slow endpoint is a provider failure, while a
    /// deadline the turn set is the turn's own budget being spent. The loop maps the
    /// second to its timed-out path so the reason code stays `budget_wall_clock`
    /// instead of turning into `provider_error`.
    pub deadline_exceeded: bool,
    /// The shared parent request pool's numbers at a refusal ([`ParentBudgetFacts`]).
    /// `None` for every provider error that did not come from a budget-pool refusal.
    pub parent_budget: Option<Box<ParentBudgetFacts>>,
}

/// The step of one HTTP attempt a failure came from (H0-A20).
///
/// The classes alone cannot say this: an endpoint that never answered and one that
/// answered and then broke both surface as [`ProviderErrorClass::Transport`], and
/// recording both as "HTTP error, no body" is a claim the first never made.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProviderErrorStage {
    /// The request never got a status line: connect, send, or a wait that ran out.
    Header,
    /// The endpoint did not answer inside the bound the caller set.
    Timeout,
    /// The status line arrived; the body after it broke or ended early.
    Stream,
    /// Bytes arrived, but not in a protocol this adapter can honour.
    Protocol,
}

impl ProviderErrorStage {
    pub fn label(self) -> &'static str {
        match self {
            ProviderErrorStage::Header => "header",
            ProviderErrorStage::Timeout => "timeout",
            ProviderErrorStage::Stream => "stream",
            ProviderErrorStage::Protocol => "protocol",
        }
    }

    /// The reason a failed request from this stage has no usage report (H0-A20).
    ///
    /// Deliberately not one string: `http_error_no_body` is a fact about the response,
    /// and a stream that broke after 11 input tokens arrived has a body. Those stages
    /// report the fact they do have — the provider never said what it cost.
    pub fn usage_missing_reason(self) -> &'static str {
        match self {
            ProviderErrorStage::Header | ProviderErrorStage::Timeout => {
                USAGE_MISSING_HTTP_ERROR_NO_BODY
            }
            ProviderErrorStage::Stream | ProviderErrorStage::Protocol => {
                USAGE_MISSING_PROVIDER_DID_NOT_REPORT
            }
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProviderErrorClass {
    /// The request never got an answer: no connection, a reset, a timeout, a body
    /// that died in flight.
    Transport,
    /// The endpoint answered, but not in the protocol we speak.
    Protocol,
    /// The answer completed, and one of its tool calls carried an `arguments` payload
    /// that is not a JSON object.
    ///
    /// Its own class rather than a flavour of [`Protocol`] because the two find
    /// different answers. A protocol violation is a verdict on the request: nothing the
    /// turn can be told would make the same bytes mean something else. An unreadable
    /// argument string is the *model's own output* being unusable — the request, the
    /// tools and the prompt were all fine — and the remedies are all on the turn's side:
    /// ask once more with a note naming the problem, or stop with the parser's words on
    /// the record. Upstream gives it a dedicated code for the same reason (`dsh`
    /// `MALFORMED_RESPONSE`, `dim` `invalid_response_data`).
    ///
    /// It is **not** retryable here: a byte-identical re-send is the provider layer's
    /// transient policy, and this failure is not transient. The bounded retries it may
    /// get (up to two per class) are decided one layer up, where the turn's own state
    /// (was anything dispatched, is the turn cancelled, does the budget still have room)
    /// is visible.
    ///
    /// [`Protocol`]: ProviderErrorClass::Protocol
    MalformedToolCall,
    /// HTTP 429: the endpoint is asking for less traffic.
    RateLimited,
    /// The endpoint's own **quota or billing** condition is spent: this key has no
    /// credit left, the account reached a hard billing limit, or billing is not active.
    ///
    /// Its own class rather than a flavour of [`RateLimited`] even though the wire
    /// mostly spells it 429: the two ask for opposite things. A rate limit says "come
    /// back with less traffic", and repeating the request is exactly the answer it
    /// wants. A spent quota says "this account cannot pay for another request", so
    /// repeating it re-sends the same request against the same empty account until the
    /// retry budget is gone — and then reports a bill as if it were congestion.
    /// Upstream separates them for the same reason (`dsh` `INSUFFICIENT_QUOTA`, the
    /// OpenAI `insufficient_quota` code that is documented as *not* a rate limit).
    ///
    /// It is **not** retryable, and a `Retry-After` arriving beside it does not make it
    /// so: no amount of waiting refills an account. The remedy is on the user's side —
    /// top up, use another key, or run a cheaper model.
    ///
    /// [`RateLimited`]: ProviderErrorClass::RateLimited
    QuotaExhausted,
    /// HTTP 5xx: the endpoint failed on its own side.
    ServerError,
    /// HTTP 4xx that is neither a credential nor a rate-limit answer (400, 404,
    /// 422…): a verdict on *this* request.
    RequestRejected,
    /// The harness refused dispatch because the shared parent request pool was empty.
    ParentBudgetExhausted,
    /// The endpoint refused this request under its **content policy**.
    ///
    /// Its own class rather than a flavour of [`RequestRejected`] because the two name
    /// different things to change. A rejected request is malformed — a bad parameter, an
    /// unknown tool, a prompt longer than the window — and the fix is in the request's
    /// shape, which the endpoint's message can usually spell out. A content refusal is a
    /// well-formed request the endpoint declines to run: re-wording it around a parser
    /// complaint, fixing a parameter or compacting the history all answer the wrong
    /// question, because the content is what has to change. Endpoints put the refusal on
    /// the same 400 a malformed parameter gets, so the status line cannot tell them
    /// apart on its own.
    ///
    /// It is **not** retryable, for the reason a rejection is not: the endpoint has
    /// pronounced on this request, and re-sending the same bytes asks the same question.
    ///
    /// [`RequestRejected`]: ProviderErrorClass::RequestRejected
    ContentFiltered,
    /// HTTP 401/403: the credential is wrong or not allowed.
    Auth,
    Cancelled,
    Internal,
}

impl ProviderErrorClass {
    /// Whether asking again could plausibly get a different answer.
    ///
    /// These are the classes where the endpoint never pronounced on the request:
    /// it asked for less traffic ([`RateLimited`]), it failed on its own side
    /// ([`ServerError`]), or nothing arrived at all ([`Transport`]). Every other
    /// class is not this layer's to repeat — a rejected request, a bad credential, a
    /// protocol violation, a cancellation, our own bug, an unreadable tool call
    /// ([`MalformedToolCall`], whose bounded retries belong to the turn, not to the wire),
    /// and the two conditions that arrive on a retryable *status* without being
    /// retryable *conditions*: a spent quota ([`QuotaExhausted`]) and a content
    /// refusal ([`ContentFiltered`]). Those two are the reason this is a predicate on
    /// the class and not on the HTTP status.
    ///
    /// [`RateLimited`]: ProviderErrorClass::RateLimited
    /// [`ServerError`]: ProviderErrorClass::ServerError
    /// [`Transport`]: ProviderErrorClass::Transport
    /// [`MalformedToolCall`]: ProviderErrorClass::MalformedToolCall
    /// [`QuotaExhausted`]: ProviderErrorClass::QuotaExhausted
    /// [`ContentFiltered`]: ProviderErrorClass::ContentFiltered
    pub fn is_retryable(self) -> bool {
        matches!(
            self,
            ProviderErrorClass::RateLimited
                | ProviderErrorClass::ServerError
                | ProviderErrorClass::Transport
        )
    }

    /// What the user can do, for the classes whose remedy the class itself names.
    ///
    /// Every failure already carries the endpoint's own words, and those words are
    /// usually the whole story. What a class adds is which of the three things went
    /// wrong: the endpoint wants less traffic, this request is wrong, or this account
    /// cannot run the request. The two classes below are exactly the ones a caller
    /// cannot infer that from — both arrive on statuses that mean something else — so
    /// they say it here instead of leaving the turn to say "HTTP 429" and be wrong
    /// about it.
    ///
    /// `None` means the class implies no remedy of its own.
    pub fn remedy(self) -> Option<&'static str> {
        match self {
            ProviderErrorClass::QuotaExhausted => Some(
                "this is not a rate limit: the endpoint's quota or billing condition for this \
                 key is spent, so waiting and retrying will not succeed. Top up the account, \
                 use another API key, or run the turn on a cheaper model",
            ),
            ProviderErrorClass::ContentFiltered => Some(
                "the endpoint refused this request under its content policy, not because the \
                 request was malformed: re-sending the same prompt is refused again. What is \
                 being asked is what has to change",
            ),
            _ => None,
        }
    }
}

impl ProviderError {
    pub fn new(class: ProviderErrorClass, message: impl Into<String>) -> ProviderError {
        ProviderError {
            class,
            message: message.into(),
            stage: None,
            observed_usage: None,
            attempts: 0,
            deadline_exceeded: false,
            parent_budget: None,
        }
    }

    pub fn cancelled() -> ProviderError {
        ProviderError::new(ProviderErrorClass::Cancelled, "stream cancelled")
    }

    /// The step this failure came from (H0-A20).
    pub fn with_stage(mut self, stage: ProviderErrorStage) -> ProviderError {
        self.stage = Some(stage);
        self
    }

    /// The usage this attempt had already observed (H0-A20). Nothing is recorded when
    /// the attempt observed nothing: an absence stays an absence.
    pub fn with_observed_usage(mut self, usage: &Usage) -> ProviderError {
        if usage.is_measured() {
            self.observed_usage = Some(Box::new(usage.clone()));
        }
        self
    }

    /// How many HTTP attempts the request spent (H0-A10).
    pub fn with_attempts(mut self, attempts: u32) -> ProviderError {
        self.attempts = attempts;
        self
    }

    /// The caller's own deadline, not the endpoint, ended this request (H0-A11).
    pub fn with_deadline_exceeded(mut self) -> ProviderError {
        self.deadline_exceeded = true;
        self
    }

    /// The shared parent request pool's facts at a refusal.
    pub fn with_parent_budget(mut self, facts: ParentBudgetFacts) -> ProviderError {
        self.parent_budget = Some(Box::new(facts));
        self
    }

    /// The usage this failure can be booked with: what the attempt measured, or an
    /// explicit absence whose reason its stage is allowed to claim (H0-A20).
    pub fn usage_for_ledger(&self) -> Usage {
        match self.observed_usage.as_deref() {
            Some(usage) if usage.is_measured() => usage.clone(),
            _ => Usage::missing(
                self.stage
                    .map(ProviderErrorStage::usage_missing_reason)
                    .unwrap_or(USAGE_MISSING_HTTP_ERROR_NO_BODY),
            ),
        }
    }
}

/// How a provider exposes its dispatch boundary to a caller with a shared pool.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DispatchAccounting {
    /// Compatibility for scripted or in-process providers with one invocation.
    SingleInvocation,
    /// Required for network adapters. Each send authorizes and records its own frame.
    PerDispatch,
}

pub trait Provider: Send + Sync {
    fn dispatch_accounting(&self) -> DispatchAccounting {
        DispatchAccounting::SingleInvocation
    }

    fn provider_id(&self) -> &str;

    /// The model this provider is wired to, when that is a property of the
    /// provider rather than of the turn.
    ///
    /// The loop prefers an explicitly configured model and only falls back to
    /// this. An empty answer means "this provider has no opinion", which a real
    /// endpoint turns into a refusal instead of silently naming some other model.
    fn default_model_id(&self) -> &str {
        ""
    }

    /// The limits the model behind this provider declares.
    ///
    /// Required, and deliberately not defaulted: the context budget, the
    /// per-request output ceiling and the compaction threshold are all derived
    /// from these two numbers, so a provider that cannot state them must say so
    /// (`None`) and let the caller refuse the turn with an actionable message.
    /// Answering with a made-up window is how a real run silently sends a 4 096
    /// token answer limit to a 128k model, or 16 000 tokens of context to a
    /// model that holds 32 000.
    fn model_limits(&self) -> Option<ModelLimits>;

    /// What this model can be asked to do, beside its window.
    ///
    /// `None` means the provider has no capabilities object at all, which is treated
    /// exactly like every capability being [`CapabilityState::Unknown`] — never as
    /// support. A defaulted `None` is deliberate: an adapter that forgets to declare is
    /// unknown-on-purpose, not silently capable.
    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        self.model_limits().map(ModelCapabilities::from_limits)
    }

    /// Whether this provider's dialect can express "do not think on this request"
    /// (H0-A13).
    ///
    /// `Unknown` for a provider that does not say: the loop then records that it asked
    /// for the downgrade. `Unsupported` is the honest answer of an adapter whose
    /// endpoint has no such field — the request cannot be downgraded, and the record
    /// has to say that instead of claiming the thinking stopped. A wire body that
    /// carries an empty placeholder object is exactly the failure this declares away.
    fn reasoning_downgrade_support(&self) -> CapabilityState {
        CapabilityState::Unknown
    }

    /// One named parent delivery request. Ordinary providers stream it normally.
    fn stream_parent_wrap_up<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.stream(request, sink, cancel)
    }

    /// Streams one model turn. Implementations must call
    /// `cancel.is_cancelled()` before issuing the request and must stop
    /// forwarding deltas once it is signalled.
    ///
    /// The request also carries the caller's own bounds ([`ProviderRequest::deadline_ms`]
    /// and [`ProviderRequest::attempts_remaining`]); an implementation that retries
    /// inside this call has to honour both, because a retry is a request on the wire.
    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>>;
}

// ---------------------------------------------------------------------------
// Tool port
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolDescriptor {
    pub name: String,
    pub implementation_version: String,
    pub effect_class: EffectClass,
    pub risk_level: RiskLevel,
    pub read_only: bool,
    pub concurrent_safe: bool,
    pub timeout_ms: u64,
    pub max_output_bytes: u64,
    pub approval_requirement: ApprovalRequirement,
    pub description: String,
    pub parameters: Value,
}

/// What repeating a failed call to a tool means.
///
/// The descriptor has always carried the three facts that decide this — `read_only`,
/// `concurrent_safe` and `effect_class` — and nothing read them together, so a turn that
/// lost a tool result had no stated answer to "may I run that again?" and answered with a
/// habit instead. The habit is `never`, which is safe and wastes a turn; the other habit is
/// `always`, which is how one write becomes two. This enum is the answer, derived from the
/// fields the tool already declared, so no tool has to be edited to state it and no tool can
/// contradict it.
///
/// The three tiers, and the predicate each one is:
///
/// | tier | predicate | why |
/// |---|---|---|
/// | `never_retry` | `effect_class.can_change_workspace()` (`Write`, `Delete`, `Execute`) | A repeat is a second side effect. The first attempt either landed or did not, and only the record can say which — re-running it is a guess with the user's files as the stake. |
/// | `safe_to_retry` | not the above, and `read_only && concurrent_safe` | The tool writes nothing and declares two copies may be in flight at once, so a repeat cannot collide with an attempt whose outcome is not yet known. |
/// | `retry_after_reconcile` | everything else | Either it declares an effect outside the workspace (`Network`, `Desktop`) or it cannot run beside itself. A retry is allowed, but only after the previous attempt's outcome has been read — otherwise the second copy runs against an attempt still in flight. |
///
/// `read_only` on a `Write`/`Delete`/`Execute` descriptor is a contradiction; the stricter
/// reading wins, because the cost of the two mistakes is not symmetric.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RetrySemantics {
    SafeToRetry,
    RetryAfterReconcile,
    NeverRetry,
}

impl RetrySemantics {
    /// The spelling the records and the prompt use.
    pub const fn as_str(self) -> &'static str {
        match self {
            RetrySemantics::SafeToRetry => "safe_to_retry",
            RetrySemantics::RetryAfterReconcile => "retry_after_reconcile",
            RetrySemantics::NeverRetry => "never_retry",
        }
    }

    /// The one clause that makes the tier mean something to a reader who has not memorised
    /// the table above. Rendered into the capability snapshot, so the model is told the
    /// contract instead of being left to infer it from the tool's name.
    pub const fn gloss(self) -> &'static str {
        match self {
            RetrySemantics::SafeToRetry => "a repeat writes nothing",
            RetrySemantics::RetryAfterReconcile => {
                "read the previous attempt's outcome before repeating"
            }
            RetrySemantics::NeverRetry => "a repeat is a second side effect",
        }
    }
}

impl ToolDescriptor {
    /// What a failed call to this tool may be repeated as.
    ///
    /// Computed, never declared: a field would have let a tool state a tier its own
    /// `effect_class` contradicts, and 100 descriptors would each have had to fill one in —
    /// most of them with a value derivable from the three fields right beside it.
    pub fn retry_semantics(&self) -> RetrySemantics {
        if self.effect_class.can_change_workspace() {
            RetrySemantics::NeverRetry
        } else if self.read_only && self.concurrent_safe {
            RetrySemantics::SafeToRetry
        } else {
            RetrySemantics::RetryAfterReconcile
        }
    }
}

/// Where a tool that truncates its own answer says so.
///
/// Two field paths into the tool's result `details`, not two values: the offset and the
/// address are per-call facts, and a declaration that carried them would have to be a
/// result. What a tool declares here is the *shape* — which of its detail fields name the
/// cut and which name the complete output — so a reader that was handed a truncated answer
/// does not have to guess at key names or re-measure the bytes.
///
/// The durable copy of every execution's bytes is the store's blob (`output_ref` on the
/// result record); this hint is about what the tool says in its own payload, which is the
/// only place a tool-specific cut (a windowed file read, a paged log) is described.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FullResultHint {
    /// Dotted path inside the tool's result `details` to the byte offset the answer stopped
    /// at (`truncated.atBytes`).
    pub truncated_at: String,
    /// Dotted path inside the tool's result `details` to the address the complete output can
    /// be read from (`truncated.fullRef`).
    pub full_result: String,
}

/// What a tool does when there is no interface to put anything on.
///
/// The default is `Refuses` because the alternative default — "run anyway, show nothing" —
/// is a promise made on behalf of a tool nobody asked. A tool that can run unattended says
/// so; a tool that would otherwise hang waiting for a person to click something must refuse,
/// and the refusal is the result.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WithoutUi {
    /// It cannot run: the call fails with a stated reason instead of waiting for nobody.
    #[default]
    Refuses,
    /// It runs, and any choice it would have asked about is the default its own arguments
    /// declared.
    UsesDeclaredDefault,
    /// It runs and needs no interface at all (a read, a computation).
    RunsSilently,
}

impl WithoutUi {
    /// The spelling the capability snapshot uses.
    pub const fn as_str(self) -> &'static str {
        match self {
            WithoutUi::Refuses => "refuses",
            WithoutUi::UsesDeclaredDefault => "uses_declared_default",
            WithoutUi::RunsSilently => "runs_silently",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalRequirement {
    None,
    OnMutation,
    Always,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MismatchClass {
    PathReplaced,
    LinkIntroduced,
    ContentChanged,
    TargetCreated,
    TargetRemoved,
    RevisionChanged,
    ToolVersionChanged,
    ArgumentDigestChanged,
    ApprovalExpired,
}

/// What the tool observed about its target at prepare time. `object_identity`
/// is what makes the exec-point recheck meaningful: comparing path strings again
/// would not detect a junction swapped in between.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TargetObservation {
    pub normalized: String,
    pub target_kind: crate::event::TargetKind,
    pub version_state: crate::event::VersionState,
    pub version: Option<String>,
    pub object_identity: Option<String>,
}

/// The static shape a shell-like tool could parse out of its arguments. The
/// permission layer reads this instead of re-parsing the command, so a tool that
/// cannot decompose its own command must say so (`opaque_constructs`).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExecShape {
    pub dialect: String,
    pub program: String,
    /// Absolute path actually resolved before spawn; `None` means a bare name
    /// search would have to decide which binary runs (P36 forbids that).
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub resolved_executable: Option<String>,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub opaque_constructs: Vec<String>,
    /// The directory the command actually runs in, resolved before authorization: a relative
    /// `cwd` against the workspace, an omitted one to the workspace itself. The call record
    /// carries it because the executable and the command line do not name it — the same
    /// `findstr` over the same argument names observes different files when it runs in two
    /// different directories.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub cwd: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PreparedCall {
    pub operation_id: String,
    pub tool_name: String,
    pub tool_implementation_version: String,
    pub arguments: Value,
    pub arguments_digest: String,
    pub target: ToolTarget,
    pub observation: Option<TargetObservation>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub exec: Option<ExecShape>,
    /// The question this call needs a person to answer, when it needs one.
    ///
    /// **The tool declares it, the loop asks it.** A tool's `prepare` fills this in with
    /// `answer: None`; the loop writes `question_pending`, waits for a person (bounded and
    /// cancellable), writes `question_answered`, and only then calls `execute` with the
    /// answer filled in. That split is the whole reason a question can be a durable fact
    /// without a tool holding a store handle: tools have no event sink, the loop has no
    /// opinion about what the question means.
    ///
    /// A tool that fills this in must read the answer from *this* field in `execute`. It
    /// may not ask anything on its own, and it may not invent an answer.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub question: Option<crate::question::QuestionAsk>,
}

/// What a turn may draw from memory, and the identities it may draw under.
///
/// Every field is filled by the host, never by the model: the user profile is the store's
/// own id, the workspace id comes from the registered workspace, the persona id from the
/// character slot. A field that is `None` means the turn did not name that scope, and a
/// memory line from a scope nobody named is not injected — "I did not say which project"
/// must not become "all projects".
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct MemoryTurnScope {
    pub profile_id: String,
    pub workspace_id: Option<String>,
    pub persona_id: Option<String>,
    pub session_id: String,
}

/// What one turn was given from memory.
///
/// The lines are already rendered for a prompt (scope, origin, observation time and entry
/// id on every line), because rendering is a policy decision — what a model is told *about*
/// a fact is part of the fact — and the loop should not have to know the memory vocabulary
/// to say it. `refs` is the same set as `id@revision`, so the turn's own record can name
/// exactly which rows it was given.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct MemoryInjection {
    pub lines: Vec<String>,
    pub refs: Vec<String>,
    /// How many visible entries did not fit the injection budget.
    pub omitted: u64,
    /// Which scopes were actually looked at, so an empty answer is explainable.
    pub scopes: Vec<String>,
}

/// Where a turn's remembered context comes from.
///
/// `None` means "this backend serves no memory", which is a different fact from "there is
/// nothing remembered": the first adds no section at all, the second adds a section saying
/// so. A backend that cannot read memory must not make the assistant claim it forgot.
pub trait MemorySource: Send + Sync {
    fn injection_for_turn(&self, scope: &MemoryTurnScope) -> Option<MemoryInjection>;
}

/// Which parent turn is asking for its children's finished work.
///
/// `turn_id` is the parent's own turn and not its session: a child belongs to the turn
/// that spawned it, so a later turn of the same session does not inherit it (§16.3).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ChildTurnScope {
    pub session_id: String,
    pub branch_id: String,
    pub turn_id: String,
}

/// One child result being folded into the parent's next request.
///
/// `text` is already rendered for a prompt, for the same reason [`MemoryInjection`] is:
/// what a model is told *about* a result is part of the result, and the loop must not have
/// to know the task vocabulary to say it. Only a summary and a reference travel here — a
/// child's full tool log never enters the parent's context (§16.3).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ChildAdoption {
    /// Rendered block for this request. Empty means "nothing to add".
    pub text: String,
    /// `taskId@resultRevision` keys the block covers. The source records acceptance by
    /// itself only once the request has actually gone out; until then the block is offered
    /// again, because a request that failed taught the model nothing.
    pub refs: Vec<String>,
}

/// One non-detached child of a parent turn that has not settled yet, with the
/// observable coordinates the durable log can name for it.
///
/// The closing wait reports these when it ends while the child is still running, so the
/// parent's terminal record can say *what* is not quiescent instead of claiming everything
/// stopped. Coordinates only: task id, phase, event high-watermark and result revision.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ChildPending {
    pub task_id: String,
    pub phase: String,
    pub last_event_seq: u64,
    pub result_revision: u64,
}

/// Where a parent turn's finished child results come from.
///
/// `None` means this deployment runs no subtasks, which is a different fact from "the
/// children have not finished": the first adds no section at all, the second legitimately
/// has nothing to add yet. `Some` with an empty [`ChildAdoption::text`] is the same as
/// `None` — a caller with nothing to say says nothing.
pub trait ChildResultSource: Send + Sync {
    /// Coordinates of the children this parent should see right now (F3B C2, §14.3).
    ///
    /// Coordinates only — task id, phase, the child's own event high-watermark, the
    /// latest result revision. No child prose ever travels here: the parent opens a child
    /// with `task.read` when it wants the words. `None` = nothing worth a line, which is
    /// also what a source that does not implement this says.
    ///
    /// The caller puts it in the **dynamic tail**, never the stable prefix: a coordinate
    /// that changes on every request must not invalidate the cached prefix.
    fn progress_coordinates(&self, _scope: &ChildTurnScope) -> Option<String> {
        None
    }

    /// Offers this round's block, or `None` when there is nothing the parent model has not
    /// already been shown.
    fn adopted_for_turn(&self, scope: &ChildTurnScope) -> Option<ChildAdoption>;

    /// The request carrying `refs` **did go out**, so the parent model has seen them.
    ///
    /// Deliberately separate from [`Self::adopted_for_turn`]: offering a block and having
    /// the model read it are different facts, and a request that failed, timed out or was
    /// cancelled taught the model nothing — the same block must be offered again. A source
    /// that records acceptance at offer time would lose a child's result to one network
    /// error, which is the "consumed means delivered" mistake §16.3 forbids.
    fn accepted(&self, scope: &ChildTurnScope, refs: &[String]);

    /// How many of this parent turn's own children have produced no result yet.
    ///
    /// Used by the closing wait (§16.3 T2): a parent about to deliver while its own child
    /// is still working waits a bounded moment so the result can still be folded into this
    /// turn. `0` closes the turn immediately — a turn that spawned nothing must never pay
    /// that wait, which is why the default answer is `0` rather than "unknown".
    fn still_running(&self, _scope: &ChildTurnScope) -> u64 {
        0
    }

    /// The same non-detached running children as [`Self::still_running`], named with their
    /// coordinates. Default empty keeps simple sources honest: a source that cannot name them
    /// still reports the count in its closing-wait outcome.
    fn pending_children(&self, _scope: &ChildTurnScope) -> Vec<ChildPending> {
        Vec::new()
    }
}

/// Which running item a unified `wait` call observes.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum AsyncWaitSelector {
    Any,
    Id(String),
    /// Internal closing drain: wake for any newly published child/exec/message activity. The
    /// caller still compares the projected coordinates before deciding that progress occurred.
    Progress,
}

/// The fact sources that share the wait entry and the next-request projection.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AsyncInputKind {
    Task,
    Exec,
    /// A structured child -> parent message (`finding` / `blocker` / `progress`).
    Message,
    /// The projection could not be read, so the wake reports that instead of a fact.
    ///
    /// It is not a completion: `wait` answers with an explicit failure and nothing is
    /// consumed, which is what keeps an unreadable store from being reported as `Idle`
    /// ("nothing is running") or `Unknown` ("no such task"), and from being reported as a
    /// finished item that never arrives.
    Unavailable,
}

/// One completed item reported by `wait`. The receipt is the same one the next request's
/// adoption block carries; it is not consumed by the wait itself.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AsyncWaitItem {
    pub kind: AsyncInputKind,
    pub task_id: String,
    pub status: String,
    /// `taskId@resultRevision` for a task, `exec:<taskId>@<revision>` for a background process.
    /// `None` when the item was already accepted by an earlier request.
    pub receipt: Option<String>,
    pub summary: String,
    pub references: Vec<String>,
}

/// Why `wait` returned.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum AsyncWaitReadiness {
    Item(AsyncWaitItem),
    Progress,
    UserSteer,
    Timeout,
    Interrupted,
    Idle,
    Unknown,
    AlreadyWaiting,
}

/// Unified async input source: one projection for the next model request, one receipt
/// acknowledgement path, and one blocking wait driven by notifications instead of polling.
///
/// Task results keep their durable store receipts; other fact sources (background process
/// terminals) join the same projection through the same `accepted` call.
pub trait AsyncInputSource: Send + Sync {
    fn pending(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        None
    }

    fn accepted(&self, _scope: &ChildTurnScope, _refs: &[String]) {}

    /// Real user steering arrived for this turn.
    fn steering_arrived(&self, _identity: &Identity) {}

    /// Real user steering arrived for this turn at the broker-assigned generation.
    ///
    /// Sources that track generations override this; the default keeps the older behavior for
    /// other sources.
    fn steering_arrived_at(&self, identity: &Identity, _generation: u64) {
        self.steering_arrived(identity);
    }

    /// The turn loop drained steering into the next request.
    fn steering_drained(&self, _identity: &Identity) {}

    /// The turn loop adopted steering through this generation.
    ///
    /// Sources that track generations override this; the default keeps the older behavior for
    /// other sources.
    fn steering_drained_at(&self, identity: &Identity, _generation: u64) {
        self.steering_drained(identity);
    }

    fn wait(
        &self,
        identity: &Identity,
        selector: AsyncWaitSelector,
        timeout: Duration,
        cancel: CancelToken,
    ) -> BoxFut<'_, AsyncWaitReadiness>;
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecheckOutcome {
    pub matched: bool,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub mismatch_class: Option<MismatchClass>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub observed_version: Option<String>,
}

impl RecheckOutcome {
    pub fn proceed() -> RecheckOutcome {
        RecheckOutcome {
            matched: true,
            mismatch_class: None,
            observed_version: None,
        }
    }

    pub fn mismatch(class: MismatchClass) -> RecheckOutcome {
        RecheckOutcome {
            matched: false,
            mismatch_class: Some(class),
            observed_version: None,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolContext {
    pub identity: Identity,
    pub workspace_root: PathBuf,
    pub permission_revision: u64,
    pub non_interactive: bool,
    /// Whether the operator's execution reach covers the whole machine, projected to one
    /// boolean fact.
    ///
    /// **Not a second vocabulary.** It is a one-way projection of
    /// `pet_permission::ExecTier::answers_scope` and the only place that produces it is the
    /// turn loop (`pet_loop`), from the policy that is in force for the call. A tool reads
    /// this fact; no tool parses a tier name, because that would be the second spelling
    /// table X14 was about.
    ///
    /// `false` is the fence, and it is the value every caller that does not know the answer
    /// must write: a context that forgot to say is a fenced context, not an open one.
    pub outside_workspace: bool,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolExecution {
    pub outcome: Outcome,
    pub summary: String,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub output: Option<Vec<u8>>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub output_digest: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub exit_code: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub error_class: Option<ErrorClass>,
    pub truncated: bool,
    /// Whether this execution is *proven* stopped. Only this flag may become
    /// `executionQuiescent=true` in the terminal record.
    pub execution_quiescent: bool,
    pub side_effect_started: bool,
    /// Structured facts the tool established about its own execution, computed by the
    /// tool's own code and never taken from the model's arguments.
    ///
    /// This is where an execution that has no single target path reports what it
    /// changed: `exec.run` attaches a [`crate::artifacts::WorkspaceChanges`] block under
    /// [`crate::artifacts::WORKSPACE_CHANGES_KEY`], which the loop reads back to build the
    /// turn's artifact ledger. Absent for a tool that has nothing of the sort to say —
    /// and, for `exec.run`, absent when nothing ran at all, which is a different fact
    /// from "it ran and changed nothing".
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub details: Option<Value>,
}

impl ToolExecution {
    pub fn succeeded(summary: impl Into<String>, output: Vec<u8>) -> ToolExecution {
        let digest = crate::canonical::sha256_digest(&output);
        ToolExecution {
            outcome: Outcome::Succeeded,
            summary: summary.into(),
            output: Some(output),
            output_digest: Some(digest),
            exit_code: None,
            error_class: None,
            truncated: false,
            execution_quiescent: true,
            side_effect_started: true,
            details: None,
        }
    }

    pub fn not_started(error: ErrorClass, summary: impl Into<String>) -> ToolExecution {
        ToolExecution {
            outcome: Outcome::NotStarted,
            summary: summary.into(),
            output: None,
            output_digest: None,
            exit_code: None,
            error_class: Some(error),
            truncated: false,
            execution_quiescent: true,
            side_effect_started: false,
            details: None,
        }
    }

    /// Fingerprints an unchanged read by revision rather than its changing read count.
    pub fn progress_digest(&self) -> String {
        self.output_digest.clone().unwrap_or_else(|| {
            let unchanged_revision = self
                .details
                .as_ref()
                .filter(|details| details[UNCHANGED_READ_KEY].as_bool() == Some(true))
                .and_then(|details| details["revision"].as_str());
            match unchanged_revision {
                Some(revision) => crate::canonical::sha256_digest(
                    format!("unchanged fs.read: {revision}").as_bytes(),
                ),
                None => crate::canonical::sha256_digest(self.summary.as_bytes()),
            }
        })
    }

    /// Attaches the structured facts a tool established about its own execution.
    pub fn with_details(mut self, details: Value) -> ToolExecution {
        self.details = Some(details);
        self
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ToolError {
    pub class: ErrorClass,
    pub message: String,
}

impl ToolError {
    pub fn invalid_input(message: impl Into<String>) -> ToolError {
        ToolError {
            class: ErrorClass::InvalidInput,
            message: message.into(),
        }
    }

    pub fn not_found(message: impl Into<String>) -> ToolError {
        ToolError {
            class: ErrorClass::NotFound,
            message: message.into(),
        }
    }

    pub fn internal(message: impl Into<String>) -> ToolError {
        ToolError {
            class: ErrorClass::InternalError,
            message: message.into(),
        }
    }
}

pub const REWIND_COMMITS_KEY: &str = "rewindCommits";

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RewindCommit {
    pub path: String,
    pub digest: Option<String>,
}

pub trait RewindPort: Send + Sync {
    fn prepare(&self, identity: &Identity, targets: &[TargetObservation]) -> Result<Value, String>;
    fn settle(
        &self,
        identity: &Identity,
        prepared: Value,
        execution: &ToolExecution,
    ) -> Result<(), String>;
}

pub trait Tool: Send + Sync {
    fn descriptor(&self) -> ToolDescriptor;

    fn rewind_targets(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        Ok(Vec::new())
    }

    /// Other filesystem inputs this prepared call reads or derives from besides
    /// `prepared.observation`, resolved by the tool's own `prepare` rules.
    ///
    /// The scope/permission checks apply to every entry as well as the primary target, so an
    /// input such as `doc.replace`'s `imagePath` cannot widen what the call may reach.
    fn auxiliary_targets(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        Ok(Vec::new())
    }

    /// Observes the version and identity of every auxiliary target that
    /// [`Tool::auxiliary_targets`] names.
    ///
    /// The loop calls this only after the permission decision admitted the call, so a tool that
    /// reads bytes to compute a version does not consume an unauthorized input. `expected` is
    /// the resolved path set the decision authorized: a tool must compare its freshly resolved
    /// physical paths against it **before** reading any content. Tools without auxiliary
    /// inputs, or whose auxiliary inputs carry no version, inherit the path-only answer.
    fn observe_auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
        expected: &[TargetObservation],
    ) -> Result<Vec<TargetObservation>, ToolError> {
        let current = self.auxiliary_targets(prepared, ctx)?;
        let moved = current.len() != expected.len()
            || current.iter().zip(expected).any(|(current, expected)| {
                current.normalized != expected.normalized
                    || current.target_kind != expected.target_kind
            });
        if moved {
            return Err(ToolError::invalid_input(
                "an auxiliary target moved from its authorized path; refusing before reading it",
            ));
        }
        Ok(current)
    }

    /// Executes the call carrying the auxiliary target observations the decision anchored.
    ///
    /// A tool that reads an auxiliary input inside its side effect must compare the bytes it
    /// finally reads against these observations and refuse before writing anything if they
    /// differ. The default forwards to [`Tool::execute`] and ignores the anchors.
    fn execute_auxiliary_anchored<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
        _authorized_auxiliary: &'a [TargetObservation],
    ) -> BoxFut<'a, ToolExecution> {
        self.execute(prepared, ctx, cancel)
    }

    fn before_delivery<'a>(
        &'a self,
        _identity: &'a Identity,
    ) -> BoxFut<'a, Result<Option<ToolCallDraft>, String>> {
        Box::pin(async { Ok(None) })
    }

    fn on_turn_end<'a>(&'a self, _identity: &'a Identity) -> BoxFut<'a, Vec<String>> {
        Box::pin(async { Vec::new() })
    }

    /// The stable JSON shape a successful result of this tool carries, when it declares one.
    ///
    /// `None` is the default and it is a **statement**: this tool makes no promise about the
    /// shape of its output, so a reader that needs a field must read the result (or its
    /// blob) rather than guess at key names. That is a worse contract than a schema and a
    /// better one than a schema nobody keeps — a declared shape that the tool then varies is
    /// how a caller starts parsing `summary` for facts that were never there.
    fn output_schema(&self) -> Option<Value> {
        None
    }

    /// Where this tool says its answer was cut, and where the whole of it can be read.
    ///
    /// Declared rather than discovered (see [`FullResultHint`]). `None` means the tool
    /// either never truncates or leaves the reader with the store's blob and no tool-specific
    /// address; both are honest, and neither is `Some` with guessed field names.
    fn full_result_hint(&self) -> Option<FullResultHint> {
        None
    }

    /// What this tool does when there is no interface (see [`WithoutUi`]).
    ///
    /// Defaults to `Refuses`: a tool that would wait for a person it cannot reach must fail
    /// with a reason, never hang. A tool that can run unattended overrides this — and a tool
    /// that starts a process is exactly the one that must state which of the two it does,
    /// because "it probably works headless" is a claim about somebody's program.
    fn without_ui(&self) -> WithoutUi {
        WithoutUi::Refuses
    }

    /// Resolves the target and records how it looked *before* anything is
    /// authorized. A tool that cannot observe its target returns
    /// `version_state=unknown` rather than pretending it is absent.
    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError>;

    /// Exec-point recheck against the binding the approval was given for.
    fn recheck(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError>;

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution>;
}

#[derive(Clone, Default)]
pub struct ToolRegistry {
    tools: BTreeMap<String, Arc<dyn Tool>>,
}

impl ToolRegistry {
    pub fn new() -> ToolRegistry {
        ToolRegistry::default()
    }

    pub fn register(&mut self, tool: Arc<dyn Tool>) -> &mut ToolRegistry {
        self.tools.insert(tool.descriptor().name, tool);
        self
    }

    pub fn get(&self, name: &str) -> Option<Arc<dyn Tool>> {
        self.tools.get(name).cloned()
    }

    pub fn names(&self) -> Vec<String> {
        self.tools.keys().cloned().collect()
    }

    /// The declarations a request carries: the tool's own words, plus the contract a caller
    /// needs **before** it calls.
    ///
    /// The retry tier rides the declaration rather than the system message on purpose. The
    /// system message is re-sent in full on every request of every turn and is at its size
    /// budget (`h0_cont::a01_…` holds the composed message under 5 000 characters); a
    /// per-tool line belongs where the per-tool declaration already is, and it costs the
    /// tools this harness actually offers instead of every turn forever. It is derived from
    /// what the descriptor already declares, so no tool can forget to state it.
    ///
    /// Everything else is opt-in and absent by default: a tool that declares no output
    /// schema, no full-result hint and no no-UI behaviour adds nothing here, which is why
    /// this adds one line per tool today and no more.
    pub fn declarations(&self) -> Vec<ToolDeclaration> {
        self.tools
            .values()
            .map(|tool| {
                let descriptor = tool.descriptor();
                let mut description = descriptor.description.clone();
                description.push_str(&format!(
                    "

retry: {} ({})",
                    descriptor.retry_semantics().as_str(),
                    descriptor.retry_semantics().gloss()
                ));
                if let Some(hint) = tool.full_result_hint() {
                    description.push_str(&format!(
                        "
full result: {} (truncation position: {})",
                        hint.full_result, hint.truncated_at
                    ));
                }
                if let WithoutUi::Refuses = tool.without_ui() {
                    // The default, and the honest one for anything that can run a program:
                    // a tool that cannot ask must not guess an answer on the user's behalf.
                    // Stated rather than implied, because "what happens when there is nobody
                    // to ask" is exactly what a caller cannot find out by trying.
                    description.push_str(
                        "
without a UI: refused rather than answered",
                    );
                }
                ToolDeclaration {
                    name: descriptor.name,
                    description,
                    parameters: descriptor.parameters,
                }
            })
            .collect()
    }
}

// ---------------------------------------------------------------------------
// Permission port
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PermissionRequest {
    pub identity: Identity,
    pub request_id: String,
    pub descriptor: ToolDescriptor,
    pub prepared: PreparedCall,
    pub permission_revision: u64,
    pub interactive: bool,
    pub ui_available: bool,
    pub mode: PermissionMode,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PermissionMode {
    Interactive,
    NonInteractive,
    Auto,
    Yolo,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PermissionOutcome {
    pub decision: Decision,
    pub decision_reason: DecisionReason,
    pub rule_source: RuleSource,
    pub permission_revision: u64,
    pub hard_guard: crate::event::HardGuard,
    pub target_binding: TargetBinding,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub approval: Option<ApprovalBlock>,
}

// ---------------------------------------------------------------------------
// Verifier port (independent evidence, G1-2 §8)
// ---------------------------------------------------------------------------

/// How a submission wants its completion claim checked.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VerifyMode {
    /// The submission carries the command that decides its own claim — the operator's
    /// criterion, run as a child process. This is the original (and default) mode, and
    /// nothing about it changed when the other one appeared.
    #[default]
    Command,
    /// The submission carries no command at all: a model may not write the criterion it
    /// is judged by. The harness checks the files this turn's own successful writes left
    /// behind — still there, still the bytes the turn observed, and (for the formats it
    /// can open) structurally readable with a non-empty body. See
    /// [`crate::artifacts::ARTIFACT_SCOPE_NOTE`] for what that pass does and does not
    /// claim.
    Artifacts,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct VerifySpec {
    #[serde(default)]
    pub mode: VerifyMode,
    /// argv of an independent command; executed as a child process. Empty in
    /// [`VerifyMode::Artifacts`], where the harness builds the checker's argv itself.
    pub command: Vec<String>,
    pub cwd: PathBuf,
    pub expect_exit_code: i32,
    /// File whose bytes the verifier digests itself, in its own process.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub expect_file: Option<PathBuf>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub expect_digest: Option<String>,
    /// The artifacts to check, last write per path, with the digest the turn read back.
    ///
    /// Supplied by the turn itself at verification time (see
    /// `pet_loop::TurnSession::verify_and_record`), never by the submission: this is the
    /// harness's own observation of what the turn wrote, and the one thing a model
    /// cannot author here is the expectation it is measured against.
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    pub artifacts: Vec<crate::artifacts::ArtifactEntry>,
}

impl VerifySpec {
    pub fn is_artifacts(&self) -> bool {
        self.mode == VerifyMode::Artifacts
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct VerifyContext {
    pub turn_id: String,
    pub verification_id: String,
    pub workspace_root: PathBuf,
    pub spec: VerifySpec,
    /// The scope the verification result is filed under.
    pub target: Identity,
    /// The caller's cancellation signal, read while the check runs. Runtime state,
    /// never part of the serialized verification identity.
    #[serde(skip)]
    pub cancel: CancelToken,
}

impl PartialEq for VerifyContext {
    fn eq(&self, other: &Self) -> bool {
        self.turn_id == other.turn_id
            && self.verification_id == other.verification_id
            && self.workspace_root == other.workspace_root
            && self.spec == other.spec
            && self.target == other.target
    }
}

impl VerifyContext {
    /// The opaque part of `verificationId`, used to build child evidence ids.
    pub fn verification_id_suffix(&self) -> String {
        self.verification_id
            .split_once(':')
            .map(|(_, rest)| rest.to_string())
            .unwrap_or_else(|| self.verification_id.clone())
    }

    pub fn target_turn_id(&self) -> String {
        self.target
            .turn_id
            .clone()
            .unwrap_or_else(|| self.turn_id.clone())
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct VerificationOutcome {
    pub verdict: Verdict,
    pub independence: VerifierIndependence,
    /// The full VerificationResult record, stored as a blob and referenced by
    /// the `verification_evidence` event.
    pub result: Value,
    pub result_digest: String,
}

pub trait Verifier: Send + Sync {
    fn verify<'a>(&'a self, ctx: VerifyContext) -> BoxFut<'a, Result<VerificationOutcome, String>>;
}

#[cfg(test)]
mod provider_error_tests {
    use super::*;

    /// `ProviderError` is the `Err` payload of every `Result<_, ProviderError>` in the
    /// ports; Clippy's `result_large_err` trips at 128 bytes. `Usage` is the bulk of the
    /// type, so it lives behind a `Box`; this guard keeps a later field from quietly
    /// growing the error back over the threshold.
    #[test]
    fn the_error_stays_below_the_large_err_threshold() {
        let size = std::mem::size_of::<ProviderError>();
        assert!(
            size <= 128,
            "ProviderError is {size} bytes, over the 128-byte limit"
        );
    }
}

#[cfg(test)]
mod usage_tests {
    use super::*;

    /// The value a caller who never measured anything gets. It must say so:
    /// `Usage::default()` used to mean "measured zero", which is how a turn with
    /// no provider report looked free.
    #[test]
    fn a_default_usage_is_a_missing_observation_not_a_zero_one() {
        let usage = Usage::default();
        assert_eq!(usage.source, UsageSource::ProviderMissing);
        assert!(!usage.is_measured());
        assert_eq!(usage.measured_total(), None);
        assert_eq!(
            usage
                .missing
                .as_ref()
                .map(|missing| missing.reason.as_str()),
            Some(USAGE_MISSING_PROVIDER_DID_NOT_REPORT)
        );
    }

    /// A provider that really did report zero tokens is a measurement, and the two
    /// cases must not collapse into each other.
    #[test]
    fn a_reported_zero_is_distinguishable_from_an_absent_report() {
        let reported = Usage::reported(0, 0);
        assert!(reported.is_measured());
        assert_eq!(reported.source, UsageSource::ProviderReported);
        assert_eq!(reported.measured_total(), Some(0));
        assert!(reported.missing.is_none());
    }

    /// Cache detail is neither required nor inventable: when the provider says
    /// nothing about cached input, the hit rate is unknown rather than 0.
    #[test]
    fn a_hit_rate_exists_only_when_the_provider_reported_cache_detail() {
        let silent = Usage::reported(1_000, 10);
        assert_eq!(silent.cached_input_tokens, None);
        assert!(!silent.cache_detail_reported());
        assert_eq!(silent.hit_rate(), None);

        let reported = Usage::reported(1_000, 10).with_cached(Some(750));
        assert!(reported.cache_detail_reported());
        assert_eq!(reported.hit_rate(), Some(0.75));

        // A reported 0 cached token is a real observation, but an empty prompt has
        // no ratio at all: neither case may produce a fabricated 0.0.
        let zero = Usage::reported(1_000, 10).with_cached(Some(0));
        assert_eq!(zero.hit_rate(), Some(0.0));
        let empty = Usage::reported(0, 0).with_cached(Some(0));
        assert_eq!(empty.hit_rate(), None);
    }

    #[test]
    fn the_missing_block_survives_a_json_round_trip() {
        let usage = Usage::reported(9, 2)
            .with_cached(Some(4))
            .with_cache_write(Some(1))
            .with_reasoning(Some(3))
            .with_source(UsageSource::ProviderStreamFinal)
            .with_raw(serde_json::json!({"prompt_tokens": 9, "prompt_cache_hit_tokens": 4}));
        let value = serde_json::to_value(&usage).expect("usage serializes");
        assert_eq!(value["cachedInputTokens"], 4);
        assert_eq!(value["cacheWriteTokens"], 1);
        assert_eq!(value["reasoningTokens"], 3);
        assert_eq!(value["source"], "provider_stream_final");
        assert_eq!(value["raw"]["prompt_cache_hit_tokens"], 4);
        let back: Usage = serde_json::from_value(value).expect("usage deserializes");
        assert_eq!(back, usage);

        let missing = serde_json::to_value(Usage::missing(USAGE_MISSING_HTTP_ERROR_NO_BODY))
            .expect("missing usage serializes");
        assert_eq!(missing["source"], "provider_missing");
        assert_eq!(missing["missing"]["reason"], "http_error_no_body");
        assert!(missing.get("cachedInputTokens").is_none());
    }
}

#[cfg(test)]
mod attempt_ledger_tests {
    use super::*;

    /// The delta a refresh staged belongs to the attempt being prepared, and is committed
    /// only when that attempt is actually sent. A retry's delta never describes the frame
    /// before it.
    #[tokio::test]
    async fn each_staged_delta_belongs_to_the_attempt_that_is_sent() {
        let ledger = AttemptLedger::new(100, 200);
        let sent = ATTEMPT_LEDGER
            .scope(ledger.clone(), async {
                AttemptLedger::stage_delta(20);
                let first = ledger.take_prepared().expect("within the cap");
                assert_eq!(first.prompt_tokens, 120);
                assert_eq!(first.delta, 20);
                ledger.record_send(first);

                AttemptLedger::stage_delta(-30);
                let second = ledger.take_prepared().expect("within the cap");
                assert_eq!(second.prompt_tokens, 70);
                assert_eq!(second.delta, -30);
                ledger.record_send(second);

                ledger.sent()
            })
            .await;
        assert_eq!(
            sent.iter()
                .map(|frame| frame.prompt_tokens)
                .collect::<Vec<_>>(),
            [120, 70]
        );
    }

    /// A prepared attempt that is cancelled before it is sent leaves no frame behind: the
    /// runner books sent attempts, not prepared ones.
    #[tokio::test]
    async fn a_prepared_delta_that_never_reaches_a_send_is_not_booked() {
        let ledger = AttemptLedger::new(100, 200);
        ATTEMPT_LEDGER
            .scope(ledger.clone(), async {
                AttemptLedger::stage_delta(50);
                let prepared = ledger.take_prepared().expect("within the cap");
                assert_eq!(prepared.prompt_tokens, 150);
                assert!(ledger.sent().is_empty());
            })
            .await;
        assert!(ledger.sent().is_empty());
    }

    /// The recovery cap is on the prompt that would really be sent, and the refusal is a
    /// local one (`stage: None`) so a caller cannot read it as an endpoint verdict.
    #[tokio::test]
    async fn a_refreshed_prompt_over_the_recovery_limit_is_refused_before_send() {
        let ledger = AttemptLedger::new(100, 119);
        let error = ATTEMPT_LEDGER
            .scope(ledger.clone(), async {
                AttemptLedger::stage_delta(20);
                ledger
                    .take_prepared()
                    .err()
                    .expect("20 tokens over the recovery limit")
            })
            .await;
        assert_eq!(error.class, ProviderErrorClass::RequestRejected);
        assert!(error.stage.is_none());
        assert!(ledger.sent().is_empty());
    }

    /// A failure is a fact about the frame that failed, never about an earlier one.
    #[tokio::test]
    async fn a_failure_stage_is_attached_to_the_frame_that_failed() {
        let ledger = AttemptLedger::new(100, 200);
        ATTEMPT_LEDGER
            .scope(ledger.clone(), async {
                for delta in [10, 0] {
                    AttemptLedger::stage_delta(delta);
                    ledger.record_send(ledger.take_prepared().expect("within the cap"));
                }
                ledger.record_failure(ProviderErrorStage::Stream);
                let sent = ledger.sent();
                assert_eq!(sent.len(), 2);
                assert!(sent[0].failure_stage.is_none());
                assert_eq!(sent[1].failure_stage, Some(ProviderErrorStage::Stream));
            })
            .await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tool_execution_outcomes_carry_their_digest() {
        let execution = ToolExecution::succeeded("wrote 5 bytes", b"hello".to_vec());
        assert_eq!(execution.outcome, Outcome::Succeeded);
        assert_eq!(
            execution.output_digest.as_deref(),
            Some(crate::canonical::sha256_digest(b"hello").as_str())
        );
        assert!(execution.execution_quiescent);
    }

    /// The three tiers of [`RetrySemantics`], one descriptor each, so each predicate has a
    /// case that would fail if the rule were changed or reordered.
    #[test]
    fn retry_semantics_has_one_case_per_tier() {
        let descriptor =
            |effect_class: EffectClass, read_only: bool, concurrent_safe: bool| ToolDescriptor {
                name: "test.tier".into(),
                implementation_version: "1".into(),
                effect_class,
                risk_level: RiskLevel::Low,
                read_only,
                concurrent_safe,
                timeout_ms: 1_000,
                max_output_bytes: 1_024,
                approval_requirement: ApprovalRequirement::None,
                description: "tier".into(),
                parameters: serde_json::json!({"type": "object"}),
            };

        // Tier 1: a read that declares two copies may run at once — a repeat writes nothing
        // and cannot collide with an attempt whose outcome is not known yet.
        assert_eq!(
            descriptor(EffectClass::Read, true, true).retry_semantics(),
            RetrySemantics::SafeToRetry
        );
        assert_eq!(
            descriptor(EffectClass::Network, true, true).retry_semantics(),
            RetrySemantics::SafeToRetry,
            "a declared read-only network tool writes nothing in the workspace either"
        );

        // Tier 2: everything that is not tier 1 and cannot change the workspace. It either
        // touches something outside the fence or cannot run beside itself.
        assert_eq!(
            descriptor(EffectClass::Read, true, false).retry_semantics(),
            RetrySemantics::RetryAfterReconcile,
            "a read that cannot run beside itself needs the first attempt's outcome first"
        );
        assert_eq!(
            descriptor(EffectClass::Network, false, true).retry_semantics(),
            RetrySemantics::RetryAfterReconcile
        );
        assert_eq!(
            descriptor(EffectClass::Desktop, false, false).retry_semantics(),
            RetrySemantics::RetryAfterReconcile
        );

        // Tier 3: a repeat is a second side effect — regardless of what the advisory
        // `read_only` flag claims, because the two readings do not cost the same when wrong.
        for effect_class in [
            EffectClass::Write,
            EffectClass::Delete,
            EffectClass::Execute,
        ] {
            assert_eq!(
                descriptor(effect_class, false, false).retry_semantics(),
                RetrySemantics::NeverRetry,
                "{effect_class:?} changes the workspace; a retry is a second effect"
            );
            assert_eq!(
                descriptor(effect_class, true, true).retry_semantics(),
                RetrySemantics::NeverRetry,
                "{effect_class:?} that also claims read_only is a contradiction, and the \
                 stricter reading wins"
            );
        }
    }

    /// The three contract declarations default to "nothing declared", and the default is the
    /// conservative one — a tool cannot become retryable or UI-independent by omission.
    #[test]
    fn tool_contract_defaults_declare_nothing() {
        struct Bare;
        impl Tool for Bare {
            fn descriptor(&self) -> ToolDescriptor {
                ToolDescriptor {
                    name: "test.bare".into(),
                    implementation_version: "1".into(),
                    effect_class: EffectClass::Read,
                    risk_level: RiskLevel::Low,
                    read_only: true,
                    concurrent_safe: true,
                    timeout_ms: 1_000,
                    max_output_bytes: 1_024,
                    approval_requirement: ApprovalRequirement::None,
                    description: "bare".into(),
                    parameters: serde_json::json!({"type": "object"}),
                }
            }

            fn prepare(
                &self,
                _arguments: &Value,
                _ctx: &ToolContext,
            ) -> Result<PreparedCall, ToolError> {
                Err(ToolError::internal("not used"))
            }

            fn recheck(
                &self,
                _prepared: &PreparedCall,
                _ctx: &ToolContext,
            ) -> Result<RecheckOutcome, ToolError> {
                Ok(RecheckOutcome::proceed())
            }

            fn execute<'a>(
                &'a self,
                _prepared: &'a PreparedCall,
                _ctx: ToolContext,
                _cancel: CancelToken,
            ) -> BoxFut<'a, ToolExecution> {
                Box::pin(async { ToolExecution::succeeded("ok", Vec::new()) })
            }
        }

        let bare = Bare;
        assert!(bare.output_schema().is_none());
        assert!(bare.full_result_hint().is_none());
        assert_eq!(
            bare.without_ui(),
            WithoutUi::Refuses,
            "an undeclared tool must refuse rather than wait for an interface"
        );
    }

    #[test]
    fn registry_declares_exactly_the_registered_tools() {
        struct Echo;
        impl Tool for Echo {
            fn descriptor(&self) -> ToolDescriptor {
                ToolDescriptor {
                    name: "test.echo".into(),
                    implementation_version: "1".into(),
                    effect_class: EffectClass::Read,
                    risk_level: RiskLevel::Low,
                    read_only: true,
                    concurrent_safe: true,
                    timeout_ms: 1_000,
                    max_output_bytes: 1_024,
                    approval_requirement: ApprovalRequirement::None,
                    description: "echo".into(),
                    parameters: serde_json::json!({"type": "object"}),
                }
            }

            fn prepare(
                &self,
                arguments: &Value,
                ctx: &ToolContext,
            ) -> Result<PreparedCall, ToolError> {
                Ok(PreparedCall {
                    operation_id: ctx.identity.operation_id.clone().unwrap_or_default(),
                    tool_name: "test.echo".into(),
                    tool_implementation_version: "1".into(),
                    arguments: arguments.clone(),
                    arguments_digest: crate::canonical::payload_digest(arguments)
                        .map_err(|error| ToolError::invalid_input(error.to_string()))?,
                    target: ToolTarget {
                        target_kind: crate::event::TargetKind::Unknown,
                        normalized_target: None,
                        version_state: None,
                        target_version: None,
                    },
                    observation: None,
                    exec: None,
                    question: None,
                })
            }

            fn recheck(
                &self,
                _prepared: &PreparedCall,
                _ctx: &ToolContext,
            ) -> Result<RecheckOutcome, ToolError> {
                Ok(RecheckOutcome::proceed())
            }

            fn execute<'a>(
                &'a self,
                prepared: &'a PreparedCall,
                _ctx: ToolContext,
                _cancel: CancelToken,
            ) -> BoxFut<'a, ToolExecution> {
                Box::pin(async move {
                    ToolExecution::succeeded("ok", prepared.arguments.to_string().into_bytes())
                })
            }
        }

        let mut registry = ToolRegistry::new();
        registry.register(Arc::new(Echo));
        assert_eq!(registry.names(), vec!["test.echo".to_string()]);
        assert_eq!(registry.declarations().len(), 1);
        assert!(registry.get("missing").is_none());
    }
}
