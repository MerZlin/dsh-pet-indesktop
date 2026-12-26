//! Provider-boundary replay: one versioned fixture, three recorded shapes, no socket.
//!
//! A fixture is one JSON document that answers a turn in one of three ways:
//!
//! * **wire exchanges** — the request body an adapter put on the wire, the answer bytes
//!   that came back, the status line, and the usage the endpoint reported. Replaying
//!   these runs the adapter's own decoder over the recorded bytes, so a replay asks "did
//!   we send the same bytes, and did we read them the same way?".
//! * **one request's event attempts** (`formatVersion: 2`) — the delta boundaries a live
//!   provider emitted, one attempt per call. Replaying these reproduces the stream and
//!   the attempts including a rate-limit fault, on a virtual clock.
//! * **several requests' event attempts** (`formatVersion: 3`) — the same event
//!   attempts, grouped by the request that produced them and kept in the order the turn
//!   made them. This is what a turn that dispatches a tool and asks again records: one
//!   entry per request, each with its own attempts, so the answer to request *n* can only
//!   be served to request *n*.
//!
//! A version-2 fixture keeps its version-2 meaning (one request); the number is bumped
//! rather than reinterpreting the old file, and a version this build does not read is
//! refused with both numbers.
//!
//! The layout:
//!
//! ```json
//! {
//!   "formatVersion": 3,
//!   "fixtureId": "openai-chat-tool-round",
//!   "providerProtocol": "openai_chat",
//!   "providerId": "openai:m",
//!   "modelId": "test-model",
//!   "limits": { "contextWindow": 131072, "maxOutputTokens": 8192 },
//!   "normalizations": [ { "pointer": "/messages/2/toolCallId", "kind": "id", "reason": "…" } ],
//!   "requests": [
//!     { "requestMatch": { "canonicalDigest": "sha256:…" }, "attempts": [ { "responses": [ … ] } ] },
//!     { "requestMatch": { "canonicalDigest": "sha256:…" }, "attempts": [ { "responses": [ … ] } ] }
//!   ]
//! }
//! ```
//!
//! A wire exchange holds the **canonical** request body (`g1-cjson-v1`, the
//! canonicalisation the event log uses) plus its digest; header **values** never appear.
//! `normalizations` declares the request positions allowed to differ between recording
//! and replay: everything else is compared byte for byte after canonicalisation, and a
//! difference anywhere else is a **miss that names the position**:
//!
//! ```text
//! fixture_miss: fixture openai-chat-basic has no exchange for this request
//!   (digest sha256:…); the closest recorded request differs at /messages/0/content
//! ```
//!
//! An event fixture has no bodies to diff, so its miss names the recorded request it
//! expected and, when the arriving digest belongs to another entry, says so:
//!
//! ```text
//! fixture_miss: fixture turn has no response for canonical request digest sha256:…
//!   . That is the digest of recorded request 2 (1-based), but request 1 is next in the
//!   recording; replay does not reorder requests
//! ```
//!
//! There is no path from this module to a socket: it holds no HTTP client and dials
//! nothing, so a replay after the endpoint has been shut down is the proof.

use std::collections::BTreeMap;
use std::fmt;
use std::path::Path;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::canonical::{canonicalize, sha256_digest};
use pet_kernel::ports::{
    BoxFut, CapabilityState, FinishReason, ModelCapabilities, ModelLimits, Provider, ProviderError,
    ProviderErrorClass, ProviderErrorStage, ProviderOutcome, ProviderRequest, ProviderSink,
    ToolCallDraft, Usage,
};
use pet_kernel::CancelToken;
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use serde_json::Value;

use crate::capabilities::DeclaredCapabilities;
use crate::fault::StreamFault;

/// The version of a fixture that answers exactly one request, and of a wire fixture.
///
/// A fixture naming any other number than this or
/// [`REPLAY_FIXTURE_MULTI_REQUEST_VERSION`] is refused with both numbers in the message: a
/// reader that guessed at a newer layout would silently drop whatever it did not
/// understand, which is how a record turns into a slightly different record.
pub const REPLAY_FIXTURE_VERSION: u32 = 2;

/// The version of an event fixture that answers several requests, in order.
///
/// The shape differs from version 2 — `requests[]` replaces the single
/// `requestMatch`/`responses`/`retryResponses` trio — so it gets its own number instead of
/// reinterpreting a version-2 file that a reader already knows how to answer.
pub const REPLAY_FIXTURE_MULTI_REQUEST_VERSION: u32 = 3;

/// What the workspace root becomes before a request is digested.
pub const WORKSPACE_PLACEHOLDER: &str = "<workspace>";

/// A recorded session: the exchanges, the declared allowances, and what they are of.
///
/// Exactly one recorded shape is present: `exchanges` for a wire recording,
/// `requests` for a multi-request event recording, or
/// `responses`/`retryResponses`/`faults` for a single-request event recording.
/// [`ReplayFixture::validate`] refuses a document that carries more than one, or none.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ReplayFixture {
    pub format_version: u32,
    pub fixture_id: String,
    pub provider_protocol: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub request_match: Option<ReplayRequestMatch>,
    #[serde(default)]
    pub responses: Vec<ReplayResponse>,
    #[serde(default)]
    pub usage: Vec<Usage>,
    #[serde(default)]
    pub faults: Vec<ReplayFault>,
    #[serde(default)]
    pub clock: ReplayClock,
    #[serde(default)]
    pub retry_responses: Vec<ReplayAttempt>,

    #[serde(default)]
    pub provider_id: String,
    #[serde(default)]
    pub model_id: String,
    #[serde(default)]
    pub limits: Option<ModelLimits>,
    /// What the recorded model declared about itself, in the descriptor shape
    /// [`DeclaredCapabilities`] reads.
    #[serde(default)]
    pub capabilities: Option<Value>,
    /// Request positions a replay may see differ, and why.
    ///
    /// On a wire fixture these are positions in the request body. On an event fixture
    /// they may only name the loop-minted operation ids of a tool round trip (see
    /// [`operation_id_sites`]): those ids are facts about one run, so a digest that bound
    /// them could never replay a turn that used a tool.
    #[serde(default)]
    pub normalizations: Vec<NormalizationSite>,
    /// The recorded wire exchanges, when this fixture is a wire recording.
    #[serde(default)]
    pub exchanges: Vec<RecordedExchange>,
    /// The recorded requests, in the order the turn made them (version 3).
    ///
    /// Empty on a version-2 event fixture and on a wire fixture; those are described by
    /// `responses`/`retryResponses`/`faults` and by `exchanges` instead.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub requests: Vec<ReplayRequestRecord>,
}

/// One request of a multi-request recording, and the attempts the turn spent on it.
///
/// `attempts` are the calls that carried *this* request: a rate limit and its retry are
/// two attempts of one entry, while the request the turn makes after a tool result is a
/// second entry.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ReplayRequestRecord {
    pub request_match: ReplayRequestMatch,
    #[serde(default)]
    pub attempts: Vec<ReplayAttempt>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ReplayRequestMatch {
    pub canonical_digest: String,
}

#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ReplayClock {
    #[serde(default)]
    pub now_ms: u64,
    #[serde(default)]
    pub advances_ms: Vec<u64>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum ReplayResponse {
    Text {
        delta: String,
    },
    Reasoning {
        delta: String,
    },
    ToolCall {
        name: String,
        arguments: Value,
    },
    Complete {
        finish_reason: ReplayFinish,
        /// Incomplete tool calls discarded by the adapter under an output-limit
        /// finish before `on_tool_call` fired. Absent on recordings made before this
        /// field existed, which replay as zero; omitted when zero or absent so
        /// non-pruned completions keep their exact legacy JSON.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        pruned_tool_calls: Option<usize>,
    },
    Empty {
        finish_reason: ReplayFinish,
    },
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ReplayFinish {
    Stop,
    Length,
    ToolUse,
    ContentFilter,
    Error,
    Cancelled,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ReplayAttempt {
    pub responses: Vec<ReplayResponse>,
    #[serde(default)]
    pub usage: Option<Usage>,
    #[serde(default)]
    pub fault: Option<ReplayFault>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ReplayFault {
    pub status: u16,
    #[serde(default)]
    pub retry_after_ms: Option<u64>,
    pub message: String,
}

/// How a declared normalization position varies between two runs.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NormalizationKind {
    /// A wall-clock value (a deadline, a creation time).
    Timestamp,
    /// An identifier minted for one call (`requestId`, a trace id).
    Id,
    /// A value drawn at random.
    Random,
    /// A counter that depends on what earlier calls spent (`attemptsRemaining`).
    Counter,
}

impl NormalizationKind {
    fn label(self) -> &'static str {
        match self {
            NormalizationKind::Timestamp => "timestamp",
            NormalizationKind::Id => "id",
            NormalizationKind::Random => "random",
            NormalizationKind::Counter => "counter",
        }
    }
}

/// One position in the request body that may differ, and why.
///
/// The pointer is a JSON Pointer into the request body (`/requestId`,
/// `/messages/0/content`). The reason is written into the fixture, so a reader can judge
/// whether the allowance is honest instead of trusting the list.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NormalizationSite {
    pub pointer: String,
    pub kind: NormalizationKind,
    pub reason: String,
}

impl NormalizationSite {
    fn replacement(&self) -> Value {
        Value::String(format!("<normalized:{}>", self.kind.label()))
    }
}

/// How a recorded response body is framed.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ResponseFraming {
    /// Server-sent events: the body is the stream text, `data:` lines and all.
    #[default]
    Sse,
    /// One JSON document (an error body).
    Json,
}

/// One request as it was sent.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecordedRequest {
    pub method: String,
    /// The path the request went to (`/v1/chat/completions`), without the host: a fixture
    /// must stay usable when the endpoint moves.
    pub path: String,
    /// Header **names**. Values are never written — not redacted, not hashed, absent.
    #[serde(default)]
    pub header_names: Vec<String>,
    /// The body, canonicalised, exactly as the adapter encoded it.
    pub body: Value,
    /// Digest of [`body`](RecordedRequest::body) as recorded (no normalization applied).
    pub raw_digest: String,
    /// Digest of the body with the declared normalization sites zeroed: what a replay
    /// is matched against.
    pub body_digest: String,
}

/// How a recorded answer failed, when it did.
#[derive(Clone, Debug, PartialEq)]
pub struct RecordedFailure {
    pub class: ProviderErrorClass,
    pub stage: Option<ProviderErrorStage>,
    pub message: String,
}

/// The class vocabulary a fixture file may spell.
///
/// The file's words are pinned here rather than derived from the enum: a rename inside
/// the kernel must not rewrite every recorded fixture, and a word this build does not
/// know is a refusal instead of a default.
fn class_name(class: ProviderErrorClass) -> &'static str {
    match class {
        ProviderErrorClass::Transport => "transport",
        ProviderErrorClass::Protocol => "protocol",
        ProviderErrorClass::MalformedToolCall => "malformed_tool_call",
        ProviderErrorClass::RateLimited => "rate_limited",
        ProviderErrorClass::QuotaExhausted => "quota_exhausted",
        ProviderErrorClass::ServerError => "server_error",
        ProviderErrorClass::RequestRejected => "request_rejected",
        ProviderErrorClass::ParentBudgetExhausted => "parent_budget_exhausted",
        ProviderErrorClass::ContentFiltered => "content_filtered",
        ProviderErrorClass::Auth => "auth",
        ProviderErrorClass::Cancelled => "cancelled",
        ProviderErrorClass::Internal => "internal",
    }
}

fn class_from_name(name: &str) -> Option<ProviderErrorClass> {
    Some(match name {
        "transport" => ProviderErrorClass::Transport,
        "protocol" => ProviderErrorClass::Protocol,
        "malformed_tool_call" => ProviderErrorClass::MalformedToolCall,
        "rate_limited" => ProviderErrorClass::RateLimited,
        "quota_exhausted" => ProviderErrorClass::QuotaExhausted,
        "server_error" => ProviderErrorClass::ServerError,
        "request_rejected" => ProviderErrorClass::RequestRejected,
        "parent_budget_exhausted" => ProviderErrorClass::ParentBudgetExhausted,
        "content_filtered" => ProviderErrorClass::ContentFiltered,
        "auth" => ProviderErrorClass::Auth,
        "cancelled" => ProviderErrorClass::Cancelled,
        "internal" => ProviderErrorClass::Internal,
        _ => return None,
    })
}

#[derive(Serialize)]
struct FailureWire<'a> {
    class: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    stage: Option<ProviderErrorStage>,
    message: &'a str,
}

impl Serialize for RecordedFailure {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        FailureWire {
            class: class_name(self.class),
            stage: self.stage,
            message: &self.message,
        }
        .serialize(serializer)
    }
}

impl<'de> Deserialize<'de> for RecordedFailure {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<RecordedFailure, D::Error> {
        #[derive(Deserialize)]
        #[serde(rename_all = "camelCase")]
        struct Raw {
            class: String,
            #[serde(default)]
            stage: Option<ProviderErrorStage>,
            #[serde(default)]
            message: String,
        }
        let raw = Raw::deserialize(deserializer)?;
        let class = class_from_name(&raw.class).ok_or_else(|| {
            serde::de::Error::custom(format!(
                "failure.class {:?} is not a class this build knows; a recorded failure \
                 must replay as the class it was recorded under",
                raw.class
            ))
        })?;
        Ok(RecordedFailure {
            class,
            stage: raw.stage,
            message: raw.message,
        })
    }
}

/// One answer as it arrived.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecordedResponse {
    pub status: u16,
    /// Header **names** only, credential-bearing ones removed by the recorder.
    #[serde(default)]
    pub header_names: Vec<String>,
    /// The body exactly as it arrived.
    pub body: String,
    pub body_digest: String,
    #[serde(default)]
    pub framing: ResponseFraming,
    /// What the endpoint reported. A replay must reproduce this number, or say that the
    /// recorded answer no longer decodes to the measurement it was recorded with.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub usage: Option<Usage>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub failure: Option<RecordedFailure>,
    /// HTTP attempts the recorded call spent (a retry that eventually answered spent
    /// more than one).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub attempts: Option<u32>,
}

/// One request/answer pair.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecordedExchange {
    /// 1-based position in the recording, so a report can name the exchange it used.
    pub sequence: u32,
    pub request: RecordedRequest,
    pub response: RecordedResponse,
}

#[derive(Debug)]
pub enum ReplayFixtureError {
    Json(String),
    Version(u32),
    Invalid(String),
    Secret(String),
}

impl fmt::Display for ReplayFixtureError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Json(reason) => write!(f, "malformed replay fixture JSON: {reason}"),
            Self::Version(version) => write!(
                f,
                "unsupported replay fixture formatVersion {version}; this build reads \
                 {REPLAY_FIXTURE_VERSION} (one request / wire exchanges) and \
                 {REPLAY_FIXTURE_MULTI_REQUEST_VERSION} (several requests)"
            ),
            Self::Invalid(reason) => write!(f, "invalid replay fixture: {reason}"),
            Self::Secret(field) => write!(
                f,
                "replay fixture contains forbidden credential field {field:?}"
            ),
        }
    }
}

impl std::error::Error for ReplayFixtureError {}

impl ReplayFixture {
    pub fn load(path: &Path) -> Result<Self, ReplayFixtureError> {
        let text = std::fs::read_to_string(path)
            .map_err(|error| ReplayFixtureError::Invalid(error.to_string()))?;
        Self::from_json(&text)
    }

    /// Writes the fixture, and refuses to write one this build could not read back.
    ///
    /// This is the only place in the crate that writes a fixture file.
    pub fn write(&self, path: &Path) -> Result<(), ReplayFixtureError> {
        let json = serde_json::to_string_pretty(self)
            .map_err(|error| ReplayFixtureError::Invalid(error.to_string()))?;
        Self::from_json(&json)?;
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|error| ReplayFixtureError::Invalid(error.to_string()))?;
        }
        std::fs::write(path, json).map_err(|error| ReplayFixtureError::Invalid(error.to_string()))
    }

    pub fn from_json(text: &str) -> Result<Self, ReplayFixtureError> {
        let value: Value = serde_json::from_str(text)
            .map_err(|error| ReplayFixtureError::Json(error.to_string()))?;
        reject_credentials(&value)?;
        let version = value
            .get("formatVersion")
            .and_then(Value::as_u64)
            .ok_or_else(|| ReplayFixtureError::Invalid("formatVersion is required".into()))?
            as u32;
        if version != REPLAY_FIXTURE_VERSION && version != REPLAY_FIXTURE_MULTI_REQUEST_VERSION {
            return Err(ReplayFixtureError::Version(version));
        }
        let fixture: Self = serde_json::from_value(value)
            .map_err(|error| ReplayFixtureError::Json(error.to_string()))?;
        fixture.validate()?;
        Ok(fixture)
    }

    /// Refuses a document whose recorded shape is ambiguous or absent.
    ///
    /// Exactly one of the three shapes may be present, and the version number must agree
    /// with it: version 2 is one request (or a wire recording), version 3 is several
    /// requests. A version-2 file read by this build answers exactly what it answered
    /// before, and a version-3 file cannot be mistaken for one.
    pub fn validate(&self) -> Result<(), ReplayFixtureError> {
        if self.fixture_id.is_empty() || self.provider_protocol.is_empty() {
            return Err(ReplayFixtureError::Invalid(
                "fixtureId and providerProtocol must be non-empty".into(),
            ));
        }
        let has_events = !self.responses.is_empty()
            || !self.retry_responses.is_empty()
            || !self.faults.is_empty()
            || !self.usage.is_empty();
        let has_requests = !self.requests.is_empty();
        if self.format_version == REPLAY_FIXTURE_MULTI_REQUEST_VERSION && !has_requests {
            return Err(ReplayFixtureError::Invalid(format!(
                "a version {} fixture records several requests and must state requests[]",
                REPLAY_FIXTURE_MULTI_REQUEST_VERSION
            )));
        }
        if self.format_version != REPLAY_FIXTURE_MULTI_REQUEST_VERSION && has_requests {
            return Err(ReplayFixtureError::Invalid(format!(
                "requests[] is the version {} shape; a version {} fixture records one request",
                REPLAY_FIXTURE_MULTI_REQUEST_VERSION, REPLAY_FIXTURE_VERSION
            )));
        }
        match (self.exchanges.is_empty(), has_events, has_requests) {
            (true, true, false) => {
                if self.request_match.is_none() {
                    return Err(ReplayFixtureError::Invalid(
                        "an event recording must state requestMatch.canonicalDigest".into(),
                    ));
                }
                self.validate_event_normalizations()?;
            }
            (true, false, true) => {
                if self.request_match.is_some() {
                    return Err(ReplayFixtureError::Invalid(
                        "a multi-request fixture states its digests in requests[], and must \
                         not also state a top-level requestMatch"
                            .into(),
                    ));
                }
                self.validate_event_normalizations()?;
                for (index, request) in self.requests.iter().enumerate() {
                    if request.request_match.canonical_digest.is_empty() {
                        return Err(ReplayFixtureError::Invalid(format!(
                            "requests[{index}] states no canonicalDigest"
                        )));
                    }
                    if request.attempts.is_empty() {
                        return Err(ReplayFixtureError::Invalid(format!(
                            "requests[{index}] records no attempt, so a replay would have \
                             nothing to answer with"
                        )));
                    }
                }
            }
            (false, false, false) => {
                if self.request_match.is_some() {
                    return Err(ReplayFixtureError::Invalid(
                        "a wire recording matches by exchange digest and must not also \
                         state requestMatch"
                            .into(),
                    ));
                }
            }
            (true, false, false) => {
                return Err(ReplayFixtureError::Invalid(
                    "this fixture records neither wire exchanges, one request's events, nor \
                     several requests"
                        .into(),
                ))
            }
            _ => {
                return Err(ReplayFixtureError::Invalid(
                    "this fixture records more than one shape of answer (wire exchanges, \
                     one request's events, several requests); one fixture answers one way"
                        .into(),
                ))
            }
        }
        Ok(())
    }

    /// An event recording may declare only the loop-minted tool call ids.
    ///
    /// A digest that bound an operation id could never replay a turn that used a tool,
    /// because the loop mints a fresh id per run; any *other* declared position would
    /// narrow the comparison for a reason the recording does not state, so it is refused.
    fn validate_event_normalizations(&self) -> Result<(), ReplayFixtureError> {
        if let Some(site) = self.normalizations.iter().find(|site| {
            site.kind != NormalizationKind::Id || !is_operation_id_pointer(&site.pointer)
        }) {
            return Err(ReplayFixtureError::Invalid(format!(
                "an event recording may declare only the loop-minted tool call ids as digest \
                 normalizations, and {} is not one of them",
                site.pointer
            )));
        }
        Ok(())
    }

    pub fn request_digest(request: &ProviderRequest) -> Result<String, ReplayFixtureError> {
        Self::request_digest_with_workspace(request, "")
    }

    /// The request digest with the workspace root treated as a declared normalization.
    ///
    /// A request's system prompt names the absolute workspace path (and the caller's own
    /// rules line repeats it), so the strict digest would bind a fixture to the directory
    /// it was recorded in. A fixture is meant to be the *turn*, not the machine: this
    /// variant replaces both spellings of the workspace root with
    /// [`WORKSPACE_PLACEHOLDER`] before canonicalising. Everything else — messages,
    /// tools, model, ceiling — is still compared exactly.
    ///
    /// `workspace_root` empty is [`ReplayFixture::request_digest`], so every caller that
    /// does not opt in keeps the old bytes.
    pub fn request_digest_with_workspace(
        request: &ProviderRequest,
        workspace_root: &str,
    ) -> Result<String, ReplayFixtureError> {
        Self::request_digest_with_sites(request, workspace_root, &[])
    }

    /// The digest a fixture's declared positions are applied to before hashing.
    ///
    /// This is the digest both sides of a recording use: the recorder computes it with
    /// the positions it declared for the request, and the replay computes it with the
    /// positions the fixture states. Any other difference is a mismatch.
    pub fn request_digest_with_sites(
        request: &ProviderRequest,
        workspace_root: &str,
        sites: &[NormalizationSite],
    ) -> Result<String, ReplayFixtureError> {
        let mut canonical = serde_json::to_value(request)
            .map_err(|error| ReplayFixtureError::Invalid(error.to_string()))?;
        if let Some(object) = canonical.as_object_mut() {
            object.remove("requestId");
            object.remove("attemptsRemaining");
            object.remove("deadlineMs");
        }
        let root = workspace_root.trim();
        if !root.is_empty() {
            normalize_workspace_paths(&mut canonical, root);
        }
        if !sites.is_empty() {
            canonical = normalized_body(&canonical, sites);
        }
        let text = canonicalize(&canonical)
            .map_err(|error| ReplayFixtureError::Invalid(error.to_string()))?;
        Ok(sha256_digest(text.as_bytes()))
    }

    fn has_wire_exchanges(&self) -> bool {
        !self.exchanges.is_empty()
    }

    /// How many requests this fixture answers: the entries of a multi-request recording,
    /// or the one request a version-2 event fixture (and a wire fixture) answers.
    pub fn request_count(&self) -> usize {
        if self.requests.is_empty() {
            1
        } else {
            self.requests.len()
        }
    }

    /// How many recorded attempts the whole fixture holds.
    ///
    /// A version-2 event fixture has one answer even when it records no attempt list; a
    /// multi-request fixture counts every entry's attempts. This is what a `--record`
    /// launch reports, so the number is the file's fact, not a guess.
    pub fn attempt_count(&self) -> usize {
        if self.requests.is_empty() {
            self.retry_responses.len().max(1)
        } else {
            self.requests
                .iter()
                .map(|request| request.attempts.len())
                .sum()
        }
    }
}

/// The positions a request history carries a loop-minted operation id in.
///
/// The turn loop names every dispatched tool call `operation:<turn>-<n>` and quotes that
/// same name back on the answering tool message. Both halves are facts about one run: the
/// loop mints a fresh id next time, while the *pairing* (which result answers which call)
/// is the part the digest has to preserve, and the message positions already carry it.
/// Recording these positions as declared normalizations is what makes a turn that used a
/// tool replayable without weakening the rest of the comparison.
pub fn operation_id_sites(request: &ProviderRequest) -> Vec<NormalizationSite> {
    let mut sites = Vec::new();
    for (index, message) in request.messages.iter().enumerate() {
        for (call, wire) in message.tool_calls.iter().enumerate() {
            if wire.id.is_empty() {
                continue;
            }
            sites.push(NormalizationSite {
                pointer: format!("/messages/{index}/toolCalls/{call}/id"),
                kind: NormalizationKind::Id,
                reason: "the loop mints a fresh operation id for every dispatched tool call"
                    .to_string(),
            });
        }
        if !message.tool_call_id.is_empty() {
            sites.push(NormalizationSite {
                pointer: format!("/messages/{index}/toolCallId"),
                kind: NormalizationKind::Id,
                reason: "the tool message quotes the operation id the loop minted for its call"
                    .to_string(),
            });
        }
    }
    sites
}

/// Whether a pointer names one of the two positions [`operation_id_sites`] produces.
pub fn is_operation_id_pointer(pointer: &str) -> bool {
    let tokens: Vec<&str> = pointer.split('/').skip(1).collect();
    match tokens.as_slice() {
        ["messages", index, "toolCallId"] => is_index(index),
        ["messages", index, "toolCalls", call, "id"] => is_index(index) && is_index(call),
        _ => false,
    }
}

fn is_index(token: &str) -> bool {
    !token.is_empty() && token.chars().all(|c| c.is_ascii_digit())
}

/// Replaces every occurrence of the workspace root in a JSON tree.
///
/// Both spellings are replaced in either direction: the canonical display form uses `/`,
/// while a task file on Windows may have been written with `\`. Replacing one and not the
/// other would make the digest depend on which separator the caller happened to type.
fn normalize_workspace_paths(value: &mut Value, workspace_root: &str) {
    let root = workspace_root.trim();
    if root.is_empty() {
        return;
    }
    let mut spellings: Vec<String> = vec![root.to_string()];
    for spelling in [root.replace('/', "\\"), root.replace('\\', "/")] {
        if !spelling.is_empty() && !spellings.contains(&spelling) {
            spellings.push(spelling);
        }
    }
    replace_paths(value, &spellings);
}

fn replace_paths(value: &mut Value, spellings: &[String]) {
    match value {
        Value::String(text) => {
            for spelling in spellings {
                if text.contains(spelling.as_str()) {
                    *text = text.replace(spelling.as_str(), WORKSPACE_PLACEHOLDER);
                }
            }
        }
        Value::Array(items) => {
            for item in items {
                replace_paths(item, spellings);
            }
        }
        Value::Object(fields) => {
            for child in fields.values_mut() {
                replace_paths(child, spellings);
            }
        }
        _ => {}
    }
}

fn reject_credentials(value: &Value) -> Result<(), ReplayFixtureError> {
    match value {
        Value::Object(fields) => {
            for (key, child) in fields {
                if crate::provider_record::is_stored_credential(key) {
                    return Err(ReplayFixtureError::Secret(key.clone()));
                }
                reject_credentials(child)?;
            }
        }
        Value::Array(items) => {
            for item in items {
                reject_credentials(item)?;
            }
        }
        _ => {}
    }
    Ok(())
}

pub(crate) fn replay_finish(reason: FinishReason) -> ReplayFinish {
    match reason {
        FinishReason::Stop => ReplayFinish::Stop,
        FinishReason::Length => ReplayFinish::Length,
        FinishReason::ToolUse => ReplayFinish::ToolUse,
        FinishReason::ContentFilter => ReplayFinish::ContentFilter,
        FinishReason::Error => ReplayFinish::Error,
        FinishReason::Cancelled => ReplayFinish::Cancelled,
    }
}

// ---------------------------------------------------------------------------------
// Canonical form and declared positions
// ---------------------------------------------------------------------------------

/// `value` with every declared position replaced by its stable placeholder.
pub(crate) fn normalized_body(value: &Value, sites: &[NormalizationSite]) -> Value {
    let mut out = value.clone();
    for site in sites {
        let tokens: Vec<&str> = site
            .pointer
            .split('/')
            .skip(1)
            .filter(|token| !token.is_empty())
            .collect();
        if tokens.is_empty() {
            continue;
        }
        if let Some(target) = resolve_mut(&mut out, &tokens) {
            *target = site.replacement();
        }
    }
    out
}

fn resolve_mut<'a>(value: &'a mut Value, tokens: &[&str]) -> Option<&'a mut Value> {
    let (first, rest) = tokens.split_first()?;
    let next = match value {
        Value::Object(map) => map.get_mut(*first)?,
        Value::Array(items) => items.get_mut(first.parse::<usize>().ok()?)?,
        _ => return None,
    };
    if rest.is_empty() {
        Some(next)
    } else {
        resolve_mut(next, rest)
    }
}

/// Every position where two values differ, as JSON Pointers.
///
/// One function, so "which positions differ" and "is this only the declared ones" cannot
/// answer differently: the allowance check subtracts this list, it does not re-walk.
fn differing_pointers(left: &Value, right: &Value) -> Vec<String> {
    let mut out = Vec::new();
    walk_diff("", left, right, &mut out);
    out
}

fn walk_diff(pointer: &str, left: &Value, right: &Value, out: &mut Vec<String>) {
    match (left, right) {
        (Value::Object(a), Value::Object(b)) => {
            let mut keys: Vec<&String> = a.keys().chain(b.keys()).collect();
            keys.sort();
            keys.dedup();
            for key in keys {
                let path = format!("{pointer}/{}", escape_pointer(key));
                match (a.get(key), b.get(key)) {
                    (Some(a), Some(b)) => walk_diff(&path, a, b, out),
                    _ => out.push(path),
                }
            }
        }
        (Value::Array(a), Value::Array(b)) => {
            if a.len() != b.len() {
                out.push(format!("{pointer}/@length"));
            }
            for (index, (a, b)) in a.iter().zip(b.iter()).enumerate() {
                walk_diff(&format!("{pointer}/{index}"), a, b, out);
            }
        }
        (a, b) if a == b => {}
        _ => out.push(pointer.to_string()),
    }
}

fn escape_pointer(key: &str) -> String {
    key.replace('~', "~0").replace('/', "~1")
}

// ---------------------------------------------------------------------------------
// Replay
// ---------------------------------------------------------------------------------

/// What one protocol contributes to a wire replay: how a request is encoded, and how a
/// recorded answer is decoded.
///
/// Both halves are the adapter's own — `openai::OpenAiCompatProvider` implements this by
/// delegating to the encoder and the accumulator the live path uses. A replay with a
/// second encoder would be comparing the fixture with itself.
pub trait FixtureCodec: Send + Sync {
    /// The protocol name a fixture must declare to be replayed through this codec.
    fn protocol(&self) -> &'static str;

    /// The body this codec's adapter would put on the wire for `request`.
    fn encode(&self, request: &ProviderRequest) -> Value;

    /// The outcome the live stream would have produced from this recorded body.
    fn decode(
        &self,
        request: &ProviderRequest,
        body: &str,
        sink: &mut dyn ProviderSink,
    ) -> Result<ProviderOutcome, StreamFault>;
}

impl FixtureCodec for crate::openai::OpenAiCompatProvider {
    fn protocol(&self) -> &'static str {
        "openai_chat"
    }

    fn encode(&self, request: &ProviderRequest) -> Value {
        self.encode_body(request)
    }

    fn decode(
        &self,
        request: &ProviderRequest,
        body: &str,
        sink: &mut dyn ProviderSink,
    ) -> Result<ProviderOutcome, StreamFault> {
        self.decode_recorded(request, body, sink)
    }
}

/// What one wire replay did, so a test can assert on the comparison rather than on prose.
#[derive(Clone, Debug, PartialEq)]
pub struct ReplayDecision {
    pub sequence: u32,
    /// Digest of the request this call made, normalized.
    pub request_digest: String,
    /// Digest of the recorded request it matched.
    pub recorded_digest: String,
    /// Whether the two canonical bodies were identical **before** normalization.
    pub byte_identical: bool,
    /// The declared positions that did differ, in the order the comparison walked them.
    pub normalized_pointers_differing: Vec<String>,
    pub status: u16,
    pub usage: Option<Usage>,
}

#[derive(Default)]
struct WireState {
    /// Sequences already served, so a second identical request gets the second exchange
    /// rather than the first one twice.
    consumed: Vec<u32>,
    decisions: Vec<ReplayDecision>,
}

/// Where an event replay is in the recording.
///
/// `current` is the entry being served (or last served); `served` counts the attempts of
/// that entry already handed out. A request that arrives out of that order never advances
/// either field: a miss leaves the position untouched, so the turn can be diagnosed
/// without the fixture moving under it.
#[derive(Default)]
struct EventState {
    current: usize,
    served: usize,
    started: bool,
}

/// One recorded attempt, ready to hand out.
struct Attempt<'a> {
    responses: &'a [ReplayResponse],
    fault: Option<&'a ReplayFault>,
    usage: Option<Usage>,
    /// 1-based position within its request's attempts.
    number: usize,
    /// Position in the recorded `clock.advancesMs` list, counted across the whole replay.
    clock_index: usize,
}

/// Answers from a fixture, and from nowhere else.
///
/// A fixture with wire exchanges is built with [`ReplayProvider::wired`], which takes the
/// codec those exchanges are replayed through. A fixture with event attempts is built
/// with [`ReplayProvider::new`]. A version-3 fixture walks its `requests` in order; a
/// version-2 fixture has one entry and keeps its single-request behaviour.
pub struct ReplayProvider {
    fixture: ReplayFixture,
    codec: Option<Arc<dyn FixtureCodec>>,
    event: Mutex<EventState>,
    wire: Mutex<WireState>,
    now_ms: AtomicU64,
    /// Every attempt handed out so far, across every request. It indexes the recorded
    /// `clock.advancesMs` list, which the recorder writes in the order calls were made.
    clock_steps: AtomicUsize,
    calls: AtomicUsize,
    /// The workspace root whose textual occurrences the event digest normalizes.
    /// Empty keeps the strict digest. Wire replay never uses this: it compares the
    /// encoded body byte for byte, which is the point of a wire fixture.
    workspace_root: String,
}

impl fmt::Debug for ReplayProvider {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("ReplayProvider")
            .field("fixture", &self.fixture.fixture_id)
            .field("protocol", &self.fixture.provider_protocol)
            .field("calls", &self.calls.load(Ordering::SeqCst))
            .finish()
    }
}

impl ReplayProvider {
    /// Builds a replay of a fixture that records event attempts.
    pub fn new(fixture: ReplayFixture) -> Self {
        let now_ms = fixture.clock.now_ms;
        Self {
            fixture,
            codec: None,
            event: Mutex::new(EventState::default()),
            wire: Mutex::new(WireState::default()),
            now_ms: AtomicU64::new(now_ms),
            clock_steps: AtomicUsize::new(0),
            calls: AtomicUsize::new(0),
            workspace_root: String::new(),
        }
    }

    /// Builds a replay of a fixture that records wire exchanges.
    ///
    /// The fixture's protocol must be the codec's protocol: a body recorded by one
    /// protocol has no meaning under another.
    pub fn wired(
        fixture: ReplayFixture,
        codec: Arc<dyn FixtureCodec>,
    ) -> Result<Self, ReplayFixtureError> {
        fixture.validate()?;
        if !fixture.has_wire_exchanges() {
            return Err(ReplayFixtureError::Invalid(
                "this fixture records events, not wire exchanges".into(),
            ));
        }
        if fixture.provider_protocol != codec.protocol() {
            return Err(ReplayFixtureError::Invalid(format!(
                "this fixture records protocol {:?} but the replay was built for {:?}; the \
                 bodies would not mean the same thing",
                fixture.provider_protocol,
                codec.protocol()
            )));
        }
        let now_ms = fixture.clock.now_ms;
        Ok(Self {
            fixture,
            codec: Some(codec),
            event: Mutex::new(EventState::default()),
            wire: Mutex::new(WireState::default()),
            now_ms: AtomicU64::new(now_ms),
            clock_steps: AtomicUsize::new(0),
            calls: AtomicUsize::new(0),
            workspace_root: String::new(),
        })
    }

    /// Normalizes textual occurrences of this workspace root before digesting an event
    /// fixture's request.
    ///
    /// The CLI sets it for `--provider replay` and `--record`, so a fixture recorded in
    /// one checkout replays in another. The kernel default is the strict digest.
    pub fn with_workspace_root(mut self, workspace_root: impl Into<String>) -> Self {
        self.workspace_root = workspace_root.into();
        self
    }

    /// Whether the request just served has another recorded attempt behind it.
    ///
    /// The transport retries a 429 inside one `stream` call; a replay hands out one
    /// recorded attempt per call, so the CLI's replay entry asks this after a retryable
    /// failure instead of inventing a ceiling of its own. It counts attempts of the
    /// request being served, never of the whole fixture: request 2's answers are not
    /// retries of request 1.
    pub fn retry_available(&self) -> bool {
        let state = self
            .event
            .lock()
            .expect("the replay state is never held across awaits");
        if self.fixture.requests.is_empty() {
            state.served < self.fixture.retry_responses.len().max(1)
        } else {
            state.started && state.served < self.fixture.requests[state.current].attempts.len()
        }
    }

    /// How many requests this fixture records.
    ///
    /// The entries of a multi-request recording, or the one request a version-2 event
    /// fixture (and a wire fixture) answers.
    pub fn recorded_requests(&self) -> usize {
        self.fixture.request_count()
    }

    pub fn now_ms(&self) -> u64 {
        self.now_ms.load(Ordering::SeqCst)
    }

    fn clock_step_index(&self) -> usize {
        self.clock_steps.load(Ordering::SeqCst)
    }

    fn advance_clock(&self, delta_ms: u64) {
        self.now_ms.fetch_add(delta_ms, Ordering::SeqCst);
    }

    /// Every wire exchange served so far, in order.
    pub fn decisions(&self) -> Vec<ReplayDecision> {
        self.wire
            .lock()
            .expect("the replay state is never held across awaits")
            .decisions
            .clone()
    }

    /// How many times `stream` was entered — including misses, which are calls the
    /// fixture could not answer.
    pub fn call_count(&self) -> usize {
        self.calls.load(Ordering::SeqCst)
    }
}

impl Provider for ReplayProvider {
    fn provider_id(&self) -> &str {
        &self.fixture.provider_id
    }

    fn default_model_id(&self) -> &str {
        &self.fixture.model_id
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        self.fixture.limits
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        let limits = self.fixture.limits?;
        let declared = self
            .fixture
            .capabilities
            .as_ref()
            .map(DeclaredCapabilities::from_descriptor)
            .unwrap_or_default();
        Some(ModelCapabilities::declared(
            limits,
            declared.image_input.unwrap_or(CapabilityState::Unknown),
            declared.tool_calling.unwrap_or(CapabilityState::Unknown),
            declared.thinking.unwrap_or(CapabilityState::Unknown),
        ))
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.calls.fetch_add(1, Ordering::SeqCst);
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            if self.fixture.has_wire_exchanges() {
                self.stream_wire(request, sink).await
            } else {
                self.stream_events(request, sink, cancel).await
            }
        })
    }
}

impl ReplayProvider {
    async fn stream_events(
        &self,
        request: ProviderRequest,
        sink: &mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> Result<ProviderOutcome, ProviderError> {
        if self.fixture.requests.is_empty() {
            self.stream_single_request(request, sink, cancel).await
        } else {
            self.stream_ordered_requests(request, sink, cancel).await
        }
    }

    /// The digest a request is matched by, with the positions this fixture declares.
    fn event_digest(&self, request: &ProviderRequest) -> Result<String, ProviderError> {
        ReplayFixture::request_digest_with_sites(
            request,
            &self.workspace_root,
            &self.fixture.normalizations,
        )
        .map_err(|error| ProviderError::new(ProviderErrorClass::Internal, error.to_string()))
    }

    /// A version-2 event fixture: one request, and every call is another attempt of it.
    ///
    /// The shape and the fallbacks are exactly what they were before multi-request
    /// fixtures existed: a call past the recorded attempts still answers with the first
    /// recorded response, because that is what this version's file means.
    async fn stream_single_request(
        &self,
        request: ProviderRequest,
        sink: &mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> Result<ProviderOutcome, ProviderError> {
        let Some(request_match) = self.fixture.request_match.as_ref() else {
            return Err(ProviderError::new(
                ProviderErrorClass::Internal,
                format!(
                    "fixture_drift: fixture {:?} records no requestMatch and no exchanges, so \
                     this build cannot say what request it answers",
                    self.fixture.fixture_id
                ),
            ));
        };
        let digest = self.event_digest(&request)?;
        if digest != request_match.canonical_digest {
            return Err(ProviderError::new(
                ProviderErrorClass::Internal,
                format!(
                    "fixture_miss: fixture {:?} has no response for canonical request digest {digest}",
                    self.fixture.fixture_id
                ),
            ));
        }
        let attempt_index = {
            let mut state = self
                .event
                .lock()
                .expect("the replay state is never held across awaits");
            let index = state.served;
            state.served += 1;
            state.started = true;
            index
        };
        let attempt = self.fixture.retry_responses.get(attempt_index);
        let fault = attempt
            .and_then(|entry| entry.fault.as_ref())
            .or_else(|| self.fixture.faults.get(attempt_index));
        let responses = attempt
            .map(|entry| entry.responses.as_slice())
            .unwrap_or(self.fixture.responses.as_slice());
        let usage = attempt
            .and_then(|entry| entry.usage.clone())
            .or_else(|| self.fixture.usage.get(attempt_index).cloned())
            .or_else(|| self.fixture.usage.first().cloned());
        self.serve_attempt(
            &request,
            sink,
            &cancel,
            Attempt {
                responses,
                fault,
                usage,
                number: attempt_index + 1,
                clock_index: attempt_index,
            },
        )
        .await
    }

    /// A version-3 event fixture: request *n* is answered by entry *n*, in order.
    ///
    /// A repeat of the request being served is its next attempt (the transport's retry);
    /// a request that belongs to a later entry is refused rather than served early, and a
    /// request that belongs to an earlier one is refused rather than served again. A miss
    /// does not move the position.
    async fn stream_ordered_requests(
        &self,
        request: ProviderRequest,
        sink: &mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> Result<ProviderOutcome, ProviderError> {
        let digest = self.event_digest(&request)?;
        let (entry, attempt_index, clock_index) = self.resolve_ordered(&digest)?;
        let attempt = &self.fixture.requests[entry].attempts[attempt_index];
        self.serve_attempt(
            &request,
            sink,
            &cancel,
            Attempt {
                responses: &attempt.responses,
                fault: attempt.fault.as_ref(),
                usage: attempt.usage.clone(),
                number: attempt_index + 1,
                clock_index,
            },
        )
        .await
    }

    /// Decides which recorded entry and attempt answers `digest`, and books the step.
    fn resolve_ordered(&self, digest: &str) -> Result<(usize, usize, usize), ProviderError> {
        let mut state = self
            .event
            .lock()
            .expect("the replay state is never held across awaits");
        let requests = &self.fixture.requests;
        if state.started {
            let current = &requests[state.current];
            if current.request_match.canonical_digest == digest {
                if state.served >= current.attempts.len() {
                    return Err(ProviderError::new(
                        ProviderErrorClass::Internal,
                        format!(
                            "fixture_miss: fixture {:?} already served all {} recorded \
                             attempt(s) of request {} (1-based); a replay answers only what \
                             was recorded, and never falls back to the network",
                            self.fixture.fixture_id,
                            current.attempts.len(),
                            state.current + 1
                        ),
                    ));
                }
                let attempt_index = state.served;
                let clock_index = self.clock_step_index();
                state.served += 1;
                return Ok((state.current, attempt_index, clock_index));
            }
        }
        let next = if state.started { state.current + 1 } else { 0 };
        let matches_next = requests
            .get(next)
            .is_some_and(|entry| entry.request_match.canonical_digest == digest);
        if matches_next {
            state.current = next;
            state.served = 1;
            state.started = true;
            return Ok((next, 0, self.clock_step_index()));
        }
        Err(self.ordered_miss(digest, &state))
    }

    /// The typed refusal a reordered or unrecorded request produces.
    ///
    /// It names the fixture, the digest that arrived, and — when the digest belongs to a
    /// recorded entry — where that entry sits relative to the one the recording expects
    /// next. The sentence about the network is not decoration: this is a refusal, not a
    /// prompt to dial the endpoint.
    fn ordered_miss(&self, digest: &str, state: &EventState) -> ProviderError {
        let requests = &self.fixture.requests;
        let expected = if state.started { state.current + 1 } else { 0 };
        let mut message = format!(
            "fixture_miss: fixture {:?} has no response for canonical request digest {digest}; \
             it records {} request(s) in order, speaking {:?}",
            self.fixture.fixture_id,
            requests.len(),
            self.fixture.provider_protocol
        );
        if let Some(index) = requests
            .iter()
            .position(|entry| entry.request_match.canonical_digest == digest)
        {
            if index < expected {
                message.push_str(&format!(
                    ". That is the digest of recorded request {} (1-based), which this replay \
                     already served or passed; a recording is replayed in the order it was \
                     made, so an earlier request may not stand in for a later one",
                    index + 1
                ));
            } else {
                message.push_str(&format!(
                    ". That is the digest of recorded request {} (1-based), but request {} is \
                     next in the recording; replay does not reorder requests",
                    index + 1,
                    expected + 1
                ));
            }
        } else if state.started {
            message.push_str(&format!(
                ". This replay is serving recorded request {} (1-based, digest {}), and this \
                 request matches none of the {} recorded requests",
                state.current + 1,
                requests[state.current].request_match.canonical_digest,
                requests.len()
            ));
        } else {
            message.push_str(&format!(
                ". The first recorded request has digest {}, and this request is not it",
                requests[0].request_match.canonical_digest
            ));
        }
        message.push_str("; replay never falls back to the network, so nothing was sent anywhere");
        ProviderError::new(ProviderErrorClass::Internal, message)
    }

    /// Hands out one recorded attempt: fault, clock, deadline, events, usage.
    async fn serve_attempt(
        &self,
        request: &ProviderRequest,
        sink: &mut dyn ProviderSink,
        cancel: &CancelToken,
        attempt: Attempt<'_>,
    ) -> Result<ProviderOutcome, ProviderError> {
        let Attempt {
            responses,
            fault,
            usage,
            number,
            clock_index,
        } = attempt;
        self.clock_steps.fetch_add(1, Ordering::SeqCst);
        if let Some(fault) = fault {
            if fault.status == 429 {
                self.advance_clock(fault.retry_after_ms.unwrap_or_default());
                return Err(ProviderError::new(
                    ProviderErrorClass::RateLimited,
                    format!("HTTP 429: {}", fault.message),
                ));
            }
        }
        let advance = self
            .fixture
            .clock
            .advances_ms
            .get(clock_index)
            .copied()
            .unwrap_or_default();
        self.advance_clock(advance);
        if request
            .deadline_ms
            .is_some_and(|deadline| self.now_ms() >= deadline)
        {
            let mut error = ProviderError::new(
                ProviderErrorClass::Transport,
                "replay request deadline exceeded",
            );
            error.deadline_exceeded = true;
            return Err(error);
        }
        let mut text = String::new();
        let mut reasoning = String::new();
        let mut tools = Vec::new();
        let mut finish = FinishReason::Stop;
        for response in responses {
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            if let ReplayResponse::Complete {
                pruned_tool_calls: Some(count),
                ..
            } = response
            {
                if *count > 0 {
                    sink.on_pruned_tool_calls(*count);
                }
            }
            match response {
                ReplayResponse::Text { delta } => {
                    sink.on_text(delta);
                    text.push_str(delta);
                }
                ReplayResponse::Reasoning { delta } => {
                    sink.on_reasoning(delta);
                    reasoning.push_str(delta);
                }
                ReplayResponse::ToolCall { name, arguments } => {
                    let call = ToolCallDraft {
                        call_index: tools.len() as u32,
                        tool_name: name.clone(),
                        arguments: arguments.clone(),
                    };
                    sink.on_tool_call(call.clone());
                    tools.push(call);
                }
                ReplayResponse::Complete { finish_reason, .. }
                | ReplayResponse::Empty { finish_reason } => {
                    finish = match finish_reason {
                        ReplayFinish::Stop => FinishReason::Stop,
                        ReplayFinish::Length => FinishReason::Length,
                        ReplayFinish::ToolUse => FinishReason::ToolUse,
                        ReplayFinish::ContentFilter => FinishReason::ContentFilter,
                        ReplayFinish::Error => FinishReason::Error,
                        ReplayFinish::Cancelled => FinishReason::Cancelled,
                    };
                }
            }
        }
        let usage = usage.unwrap_or_default();
        sink.on_usage(usage.clone());
        Ok(ProviderOutcome {
            finish_reason: finish,
            usage,
            text,
            reasoning,
            tool_calls: tools,
            // The attempt this call consumed, so a caller that walked a recorded 429 and
            // its retry books the retry the way the transport would have.
            attempts: u32::try_from(number).unwrap_or(u32::MAX),
        })
    }

    async fn stream_wire(
        &self,
        request: ProviderRequest,
        sink: &mut dyn ProviderSink,
    ) -> Result<ProviderOutcome, ProviderError> {
        let Some(codec) = self.codec.as_ref() else {
            return Err(ProviderError::new(
                ProviderErrorClass::Internal,
                format!(
                    "fixture_drift: fixture {:?} records wire exchanges and this replay holds \
                     no codec; build it with ReplayProvider::wired",
                    self.fixture.fixture_id
                ),
            ));
        };
        let body = codec.encode(&request);
        let outcome = self.match_exchange(&body);
        let exchange = match outcome {
            MatchOutcome::Matched {
                sequence,
                byte_identical,
                recorded_digest,
                request_digest,
                differing_declared,
            } => {
                let exchange = self
                    .fixture
                    .exchanges
                    .iter()
                    .find(|exchange| exchange.sequence == sequence)
                    .expect("the exchange this replay just matched");
                self.wire
                    .lock()
                    .expect("the replay state is never held across awaits")
                    .decisions
                    .push(ReplayDecision {
                        sequence,
                        request_digest,
                        recorded_digest,
                        byte_identical,
                        normalized_pointers_differing: differing_declared,
                        status: exchange.response.status,
                        usage: exchange.response.usage.clone(),
                    });
                exchange
            }
            MatchOutcome::Miss {
                digest,
                already_served,
                closest,
            } => {
                return Err(self.miss_error(&request, &body, &digest, already_served, closest));
            }
        };

        if let Some(failure) = &exchange.response.failure {
            // A recorded failure replays as itself: same class, same stage, same
            // words, same attempt count. A replay that turned a 429 into an answer
            // would be inventing a result.
            let mut error = ProviderError::new(failure.class, failure.message.clone());
            error.stage = failure.stage;
            error.attempts = exchange.response.attempts.unwrap_or(1);
            return Err(error);
        }
        if !(200..300).contains(&exchange.response.status) {
            // A recorded non-success status with no recorded failure is a fixture that
            // says "this failed" without saying how. Refused rather than guessed at:
            // guessing the class is guessing whether the turn should retry.
            return Err(ProviderError::new(
                ProviderErrorClass::Internal,
                format!(
                    "fixture_drift: exchange {} recorded HTTP {} but no failure record, \
                     so this build cannot say which class it was",
                    exchange.sequence, exchange.response.status
                ),
            ));
        }
        if exchange.response.framing == ResponseFraming::Json {
            // A successful JSON body is not an answer this build decodes: every
            // adapter here reads SSE. Saying so is better than running the SSE
            // accumulator over a document that was never framed that way.
            return Err(ProviderError::new(
                ProviderErrorClass::Internal,
                format!(
                    "fixture_drift: exchange {} recorded a JSON-framed success, and this \
                     build decodes SSE bodies only",
                    exchange.sequence
                ),
            ));
        }
        let mut outcome = codec
            .decode(&request, &exchange.response.body, sink)
            .map_err(|fault| {
                ProviderError::new(
                    fault.class,
                    format!(
                        "fixture_drift: the recorded answer for exchange {} no longer \
                         decodes: {}",
                        exchange.sequence, fault.message
                    ),
                )
            })?;
        outcome.attempts = exchange.response.attempts.unwrap_or(1);
        if let Some(recorded) = &exchange.response.usage {
            if !same_measurement(recorded, &outcome.usage) {
                return Err(ProviderError::new(
                    ProviderErrorClass::Internal,
                    format!(
                        "fixture_drift: the recorded answer for exchange {} was recorded \
                         with usage {} but decodes to {}; the record is no longer the \
                         measurement it was taken with",
                        exchange.sequence,
                        describe_usage(recorded),
                        describe_usage(&outcome.usage)
                    ),
                ));
            }
        }
        Ok(outcome)
    }

    fn match_exchange(&self, body: &Value) -> MatchOutcome {
        let digest_sites = &self.fixture.normalizations;
        let digest = {
            let normalized = normalized_body(body, digest_sites);
            let text = canonicalize(&normalized).expect("a replay body must be canonical JSON");
            sha256_digest(text.as_bytes())
        };
        let canonical = canonicalize(body).expect("a replay body must be canonical JSON");
        let mut state = self
            .wire
            .lock()
            .expect("the replay state is never held across awaits");
        for exchange in &self.fixture.exchanges {
            if exchange.request.body_digest != digest {
                continue;
            }
            if state.consumed.contains(&exchange.sequence) {
                continue;
            }
            let recorded =
                canonicalize(&exchange.request.body).expect("a recorded body is canonical");
            let differing = differing_pointers(body, &exchange.request.body);
            let declared: Vec<String> = differing
                .into_iter()
                .filter(|pointer| digest_sites.iter().any(|site| &site.pointer == pointer))
                .collect();
            state.consumed.push(exchange.sequence);
            return MatchOutcome::Matched {
                sequence: exchange.sequence,
                byte_identical: canonical == recorded,
                recorded_digest: exchange.request.body_digest.clone(),
                request_digest: digest,
                differing_declared: declared,
            };
        }
        // No digest match. Two honest answers remain: this request was already served
        // (a repeat the recording only holds once), or the fixture never saw it.
        let replayed = self
            .fixture
            .exchanges
            .iter()
            .find(|exchange| exchange.request.body_digest == digest)
            .map(|exchange| exchange.sequence);
        MatchOutcome::Miss {
            digest,
            already_served: replayed,
            closest: self.closest(body),
        }
    }

    /// The recorded exchange that differs least, so a miss can name *where* it differs
    /// instead of only that it does.
    fn closest(&self, body: &Value) -> Option<(u32, Vec<String>)> {
        self.fixture
            .exchanges
            .iter()
            .map(|exchange| {
                (
                    exchange.sequence,
                    differing_pointers(body, &exchange.request.body),
                )
            })
            .min_by_key(|(_, differing)| differing.len())
            .filter(|(_, differing)| !differing.is_empty())
    }

    /// The typed refusal a miss produces, naming the fixture, the request it could not
    /// serve and — when one exists — the recorded request it came closest to.
    fn miss_error(
        &self,
        request: &ProviderRequest,
        body: &Value,
        digest: &str,
        already_served: Option<u32>,
        closest: Option<(u32, Vec<String>)>,
    ) -> ProviderError {
        let mut message = format!(
            "fixture_miss: fixture {:?} has no exchange for this request (digest {}); \
             {} exchange(s) recorded, speaking {:?}",
            self.fixture.fixture_id,
            digest,
            self.fixture.exchanges.len(),
            self.fixture.provider_protocol
        );
        if let Some(sequence) = already_served {
            message.push_str(&format!(
                ". Exchange {sequence} already served this exact request, and this fixture \
                 records only one answer to it"
            ));
        }
        if let Some((sequence, differing)) = closest {
            let named: Vec<String> = differing.iter().take(4).cloned().collect();
            let declared: Vec<&str> = differing
                .iter()
                .filter(|pointer| {
                    self.fixture
                        .normalizations
                        .iter()
                        .any(|site| &site.pointer == *pointer)
                })
                .map(String::as_str)
                .collect();
            let undeclared: Vec<&str> = differing
                .iter()
                .filter(|pointer| !declared.contains(&pointer.as_str()))
                .map(String::as_str)
                .collect();
            message.push_str(&format!(
                ". The closest recorded request (exchange {sequence}) differs at {}",
                named.join(", ")
            ));
            if !undeclared.is_empty() {
                message.push_str(&format!(
                    "; {} is not a declared normalization site, so it is a mismatch and not \
                     an allowed difference",
                    undeclared.join(", ")
                ));
            }
        }
        message.push_str(&format!("; request: {}", summarize_request(request, body)));
        // No fallback: this is a refusal, not a prompt to dial the endpoint. The
        // sentence says so where it would otherwise be asked.
        message.push_str("; replay never falls back to the network, so nothing was sent anywhere");
        ProviderError::new(ProviderErrorClass::Internal, message)
    }
}

enum MatchOutcome {
    Matched {
        sequence: u32,
        byte_identical: bool,
        recorded_digest: String,
        request_digest: String,
        differing_declared: Vec<String>,
    },
    Miss {
        digest: String,
        already_served: Option<u32>,
        closest: Option<(u32, Vec<String>)>,
    },
}

/// Whether two usages report the same measurement: the five numbers, and nothing else.
///
/// `source` says *where in the stream* the object arrived (`providerReported` versus
/// `providerStreamFinal`), and `raw` is the provider's object verbatim — both are
/// re-derived by the decoder from the recorded body, so a replay that pinned them would
/// be comparing a record with its own parse. The numbers are what the endpoint charged,
/// and those must replay exactly.
fn same_measurement(left: &Usage, right: &Usage) -> bool {
    left.input_tokens == right.input_tokens
        && left.output_tokens == right.output_tokens
        && left.cached_input_tokens == right.cached_input_tokens
        && left.cache_write_tokens == right.cache_write_tokens
        && left.reasoning_tokens == right.reasoning_tokens
}

fn describe_usage(usage: &Usage) -> String {
    format!(
        "input {} / output {} (source {:?})",
        usage.input_tokens, usage.output_tokens, usage.source
    )
}

/// A request in one line, for a miss message: enough to recognise it, not enough to be a
/// transcript.
fn summarize_request(request: &ProviderRequest, body: &Value) -> String {
    let last = request
        .messages
        .last()
        .map(|message| {
            let text: String = message.text.chars().take(120).collect();
            format!("{:?}", text)
        })
        .unwrap_or_else(|| "<no messages>".to_string());
    let tools: Vec<&str> = request
        .tools
        .iter()
        .map(|tool| tool.name.as_str())
        .collect();
    format!(
        "provider {:?}, model {:?}, {} message(s), last {:?}, tools [{}], wire keys [{}]",
        request.provider_id,
        request.model_id,
        request.messages.len(),
        last,
        tools.join(", "),
        body.as_object()
            .map(|map| map.keys().cloned().collect::<Vec<_>>().join(", "))
            .unwrap_or_default()
    )
}

impl ReplayFixture {
    /// The exchanges one fixture records, as a convenience for a caller that wants to
    /// look one up by sequence.
    pub fn exchange(&self, sequence: u32) -> Option<&RecordedExchange> {
        self.exchanges
            .iter()
            .find(|exchange| exchange.sequence == sequence)
    }

    /// The declared positions, keyed by pointer, for a report.
    pub fn declared_pointers(&self) -> BTreeMap<String, &'static str> {
        self.normalizations
            .iter()
            .map(|site| {
                (
                    site.pointer.clone(),
                    match site.kind {
                        NormalizationKind::Timestamp => "timestamp",
                        NormalizationKind::Id => "id",
                        NormalizationKind::Random => "random",
                        NormalizationKind::Counter => "counter",
                    },
                )
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::ports::{ChatMessage, Role, WireToolCall};

    /// A request whose assistant turn asked for one tool and whose tool message answered it, with
    /// neither id empty: the two positions [`operation_id_sites`] names.
    fn request_with_one_tool_round() -> ProviderRequest {
        let mut assistant = ChatMessage::new(Role::Assistant, "");
        assistant.tool_calls = vec![WireToolCall {
            id: "operation:t1-1".to_string(),
            name: "fs.read".to_string(),
            arguments: "{}".to_string(),
        }];
        let mut tool = ChatMessage::new(Role::Tool, "ok");
        tool.tool_call_id = "operation:t1-1".to_string();
        ProviderRequest {
            request_id: "request:t1-2".to_string(),
            provider_id: "test-scripted".to_string(),
            model_id: "test-model".to_string(),
            messages: vec![ChatMessage::new(Role::User, "read it"), assistant, tool],
            tools: Vec::new(),
            max_tokens: 16,
            reasoning_enabled: false,
            attempts_remaining: u32::MAX,
            deadline_ms: None,
        }
    }

    /// The producer and the reader name the same two positions: every site
    /// [`operation_id_sites`] emits is one this predicate accepts, and the pointer shape is the
    /// one a recorded fixture already carries.
    #[test]
    fn the_pointer_the_sites_produce_is_the_pointer_the_predicate_accepts() {
        let sites = operation_id_sites(&request_with_one_tool_round());
        let pointers: Vec<&str> = sites.iter().map(|site| site.pointer.as_str()).collect();
        assert_eq!(
            pointers,
            ["/messages/1/toolCalls/0/id", "/messages/2/toolCallId"]
        );
        assert!(sites.iter().all(|site| site.kind == NormalizationKind::Id));
        assert!(
            pointers
                .iter()
                .all(|pointer| is_operation_id_pointer(pointer)),
            "a site this module declares must be readable by this module: {pointers:?}"
        );
    }

    /// The grammar is exact, not lenient: an index is ASCII digits and nothing else, both halves
    /// of a call pointer must be present, and the leading slash is part of the pointer. A
    /// lenient grammar would let a fixture declare a normalization over a position the loop
    /// never mints, which is exactly the narrowing the validation refuses.
    #[test]
    fn the_operation_id_pointer_grammar_accepts_only_the_two_real_positions() {
        for accepted in [
            "/messages/0/toolCallId",
            "/messages/12/toolCallId",
            "/messages/0/toolCalls/0/id",
            "/messages/10/toolCalls/35/id",
        ] {
            assert!(is_operation_id_pointer(accepted), "{accepted}");
        }
        for refused in [
            "",
            "/",
            // No leading slash: the split's first segment is the one `skip(1)` removes.
            "messages/0/toolCallId",
            // A second slash leaves that removed segment empty and shifts nothing else:
            // the boundary is one skipped segment, not "drop empty segments".
            "//messages/0/toolCallId",
            "//messages/0/toolCalls/1/id",
            // An index must be a whole number of ASCII digits.
            "/messages//toolCallId",
            "/messages/0x/toolCallId",
            "/messages/-1/toolCallId",
            "/messages/1.5/toolCallId",
            // A call pointer needs both halves and ends at the id leaf.
            "/messages/0/toolCalls//id",
            "/messages/0/toolCalls/1",
            "/messages/0/toolCalls/1/id/",
            "/messages/0/toolCalls/1/id/extra",
            // A trailing slash leaves an empty segment, which names nothing.
            "/messages/0/toolCallId/",
            // The leaves are the wire spellings the loop writes, not near-misses.
            "/messages/0/ToolCallId",
            "/messages/0/toolCallId2",
            "/messages/0/toolCalls/1/toolCallId",
            // A full-width digit is not an ASCII digit.
            "/messages/０/toolCallId",
            "/other/0/toolCallId",
        ] {
            assert!(!is_operation_id_pointer(refused), "{refused}");
        }
    }

    /// An empty id names no position: the loop never mints one, so a site there would declare a
    /// normalization over nothing at all.
    #[test]
    fn a_message_without_a_minted_id_declares_no_site() {
        let mut request = request_with_one_tool_round();
        request.messages[1].tool_calls[0].id.clear();
        request.messages[2].tool_call_id.clear();
        assert!(operation_id_sites(&request).is_empty());
    }

    /// Both accepted shapes walk a position the body really has, and the walk changes exactly
    /// those positions: the grammar and `resolve_mut` read one pointer, and a grammar that
    /// accepted a shape the walk cannot reach would declare an allowance that moves no byte.
    #[test]
    fn both_accepted_pointer_shapes_resolve_in_the_request_body() {
        let request = request_with_one_tool_round();
        let sites = operation_id_sites(&request);
        let body = serde_json::to_value(&request).expect("a request serializes");
        let normalized = normalized_body(&body, &sites);
        assert_eq!(
            normalized["messages"][1]["toolCalls"][0]["id"],
            "<normalized:id>"
        );
        assert_eq!(normalized["messages"][2]["toolCallId"], "<normalized:id>");
        assert_eq!(
            differing_pointers(&body, &normalized),
            vec![
                "/messages/1/toolCalls/0/id".to_string(),
                "/messages/2/toolCallId".to_string(),
            ],
            "the sites narrow the two minted ids and nothing else"
        );
    }

    /// The same turn replayed after the loop minted a fresh id is the same turn: the strict
    /// digest sees two requests, the digest with the sites applied sees one.
    #[test]
    fn a_reminted_operation_id_is_not_a_different_request() {
        let first = request_with_one_tool_round();
        let mut second = request_with_one_tool_round();
        second.messages[1].tool_calls[0].id = "operation:t7-3".to_string();
        second.messages[2].tool_call_id = "operation:t7-3".to_string();
        assert_ne!(
            ReplayFixture::request_digest(&first).expect("digest"),
            ReplayFixture::request_digest(&second).expect("digest"),
            "without the declaration the ids are part of the request"
        );
        let with_sites = |request: &ProviderRequest| {
            ReplayFixture::request_digest_with_sites(request, "", &operation_id_sites(request))
                .expect("digest")
        };
        assert_eq!(
            with_sites(&first),
            with_sites(&second),
            "the minted id is the one fact these sites declare"
        );
    }
}
