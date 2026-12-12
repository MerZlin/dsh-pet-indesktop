//! A recorded provider exchange, replayed with no socket.
//!
//! The scripted provider ([`crate::script`]) answers from a *script written by hand*:
//! it says what the model should have said. This module answers from a *record*: the
//! request body a real adapter put on the wire, the answer body that came back, the
//! status line, and the usage the endpoint reported. The difference matters for one
//! question only, and it is the question this batch is about: **did the harness send
//! the same bytes as before, and did it read them the same way?**
//!
//! ## What a fixture is
//!
//! One versioned JSON document (`formatVersion: 1`) holding a list of exchanges:
//!
//! ```json
//! {
//!   "formatVersion": 1,
//!   "fixtureId": "openai-chat-basic",
//!   "providerProtocol": "openai_chat",
//!   "providerId": "openai:m",
//!   "modelId": "test-model",
//!   "limits": { "contextWindow": 131072, "maxOutputTokens": 8192 },
//!   "normalizations": [ { "pointer": "/requestId", "kind": "id", "reason": "…" } ],
//!   "exchanges": [ { "sequence": 1, "request": { … }, "response": { … } } ]
//! }
//! ```
//!
//! * `request` holds the **canonical** body (`g1-cjson-v1`, the same canonicalisation
//!   the event log uses) plus its digest; no header **value** is ever written, and
//!   credential-bearing header names and body fields are dropped by the recorder.
//! * `response` holds the bytes that arrived (an SSE stream or a JSON error body), the
//!   status line, and the usage the endpoint reported.
//! * `normalizations` is the declared list of positions allowed to differ between the
//!   recording and a replay — see below.
//!
//! ## The one thing a fixture is allowed to forget
//!
//! Some request positions are volatile by design: the loop mints a new `requestId` for
//! every call, `attemptsRemaining` reflects what earlier calls spent, and `deadlineMs`
//! is what was left of the wall clock. A fixture declares those positions, and only
//! those may differ. Everything else is compared byte for byte after canonicalisation,
//! and a difference anywhere else is a **miss that names the position**, not a loose
//! match:
//!
//! ```text
//! fixture_miss: fixture openai-chat-basic has no exchange for this request
//!   (digest sha256:…); the closest recorded request differs at /messages/0/content
//! ```
//!
//! ## No fallback, ever
//!
//! A miss is a `ProviderError` whose message starts with `fixture_miss`. There is no
//! path from this module to a socket: it holds no HTTP client, dials nothing, and a
//! test that replays after the recorded endpoint has been shut down is the proof.

use std::collections::BTreeMap;
use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde::{Deserialize, Deserializer, Serialize, Serializer};
use serde_json::Value;

use pet_kernel::canonical::canonicalize;
use pet_kernel::ports::{
    BoxFut, ModelCapabilities, ModelLimits, Provider, ProviderError, ProviderErrorClass,
    ProviderErrorStage, ProviderOutcome, ProviderRequest, ProviderSink, Usage,
};
use pet_kernel::CancelToken;

use crate::capabilities::DeclaredCapabilities;
use crate::fault::StreamFault;

/// The only fixture layout this build reads.
///
/// A fixture naming any other number is refused with both numbers in the message: a
/// reader that guessed at a newer layout would silently drop whatever it did not
/// understand, which is how a record turns into a slightly different record.
pub const FIXTURE_FORMAT_VERSION: u32 = 1;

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

/// One position in the request body that is allowed to differ, and why.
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

/// A recorded session: the exchanges, the declared allowances, and what they are of.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WireFixture {
    pub format_version: u32,
    pub fixture_id: String,
    /// The protocol the recorded bodies speak (`openai_chat`).
    pub provider_protocol: String,
    pub provider_id: String,
    pub model_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub limits: Option<ModelLimits>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub capabilities: Option<Value>,
    #[serde(default)]
    pub normalizations: Vec<NormalizationSite>,
    #[serde(default)]
    pub exchanges: Vec<RecordedExchange>,
}

impl WireFixture {
    /// Reads a fixture, refusing a layout this build cannot honour.
    ///
    /// The version is read **before** the document is deserialised: a file from the
    /// future may hold fields this build has never heard of, and reporting it as a
    /// parse error would hide the one fact that matters (which version it was).
    pub fn from_json(text: &str) -> Result<WireFixture, FixtureError> {
        let value: Value = serde_json::from_str(text).map_err(|error| FixtureError::Format {
            reason: error.to_string(),
        })?;
        let found = value
            .get("formatVersion")
            .and_then(Value::as_u64)
            .ok_or_else(|| FixtureError::Format {
                reason: "the document states no `formatVersion`, so this build cannot tell \
                         which fixture layout it is reading"
                    .to_string(),
            })? as u32;
        if found != FIXTURE_FORMAT_VERSION {
            return Err(FixtureError::Version {
                found,
                supported: FIXTURE_FORMAT_VERSION,
            });
        }
        serde_json::from_value(value).map_err(|error| FixtureError::Format {
            reason: error.to_string(),
        })
    }

    pub fn load(path: &Path) -> Result<WireFixture, FixtureError> {
        let text = std::fs::read_to_string(path).map_err(|error| FixtureError::Io {
            path: path.to_path_buf(),
            reason: error.to_string(),
        })?;
        WireFixture::from_json(&text)
    }

    /// The canonical spelling of a value (`g1-cjson-v1`): the same bytes the event log
    /// hashes, so "byte for byte" means one thing in this build.
    pub fn canonical(value: &Value) -> Result<String, FixtureError> {
        canonicalize(value).map_err(|error| FixtureError::Format {
            reason: format!("a fixture body must be canonical JSON: {error}"),
        })
    }
}

/// Why a fixture or a replay could not proceed.
#[derive(Clone, Debug, PartialEq)]
pub enum FixtureError {
    /// The document is not JSON, or does not have the shape this build reads.
    Format {
        reason: String,
    },
    /// A layout this build does not implement.
    Version {
        found: u32,
        supported: u32,
    },
    Io {
        path: PathBuf,
        reason: String,
    },
    /// A value the caller declared secret appears in the serialised fixture, so nothing
    /// was written.
    SecretLeak {
        detail: String,
    },
    /// The fixture speaks one protocol and the replay was handed another protocol's codec.
    Protocol {
        declared: String,
        codec: &'static str,
    },
}

impl fmt::Display for FixtureError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            FixtureError::Format { reason } => {
                write!(formatter, "not a fixture this build reads: {reason}")
            }
            FixtureError::Version { found, supported } => write!(
                formatter,
                "this fixture states formatVersion {found}; this build reads \
                 formatVersion {supported} only (a newer layout must be read by the build \
                 that wrote it, not guessed at here)"
            ),
            FixtureError::Io { path, reason } => {
                write!(formatter, "{}: {reason}", path.display())
            }
            FixtureError::SecretLeak { detail } => {
                write!(formatter, "refusing to write this fixture: {detail}")
            }
            FixtureError::Protocol { declared, codec } => write!(
                formatter,
                "this fixture records protocol {declared:?} but the replay was built for \
                 {codec:?}; the bodies would not mean the same thing"
            ),
        }
    }
}

impl std::error::Error for FixtureError {}

// ---------------------------------------------------------------------------------
// Redaction
// ---------------------------------------------------------------------------------

/// Header names that carry a credential, a session, or a secret. Dropped entirely.
const CREDENTIAL_HEADERS: &[&str] = &[
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "api-key",
    "x-goog-api-key",
    "x-auth-token",
    "x-amz-security-token",
    "x-session-token",
    "authentication",
];

/// Body fields that carry a credential. Dropped, along with their values.
const CREDENTIAL_FIELDS: &[&str] = &[
    "api_key",
    "apikey",
    "api-key",
    "authorization",
    "auth",
    "password",
    "secret",
    "client_secret",
    "access_token",
    "refresh_token",
    "session_token",
    "id_token",
    "bearer",
    "cookie",
    "set-cookie",
];

/// The header names that may be recorded: sorted, deduplicated, credential-free.
///
/// Values are not passed in at all — a fixture stores names, so "we forgot to redact the
/// value" is not a mistake this layer can make.
pub fn sanitize_header_names<I, S>(names: I) -> Vec<String>
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let mut kept: Vec<String> = names
        .into_iter()
        .map(|name| name.as_ref().trim().to_ascii_lowercase())
        .filter(|name| !name.is_empty())
        .filter(|name| !CREDENTIAL_HEADERS.contains(&name.as_str()))
        .collect();
    kept.sort();
    kept.dedup();
    kept
}

/// Removes credential-bearing fields from a body, in place, at any depth.
pub fn sanitize_body(value: &mut Value) {
    match value {
        Value::Object(map) => {
            map.retain(|key, _| {
                let lowered = key.to_ascii_lowercase();
                !CREDENTIAL_FIELDS.contains(&lowered.as_str())
            });
            for (_, child) in map.iter_mut() {
                sanitize_body(child);
            }
        }
        Value::Array(items) => {
            for item in items.iter_mut() {
                sanitize_body(item);
            }
        }
        _ => {}
    }
}

/// Replaces every occurrence of a known secret in a text with a marker.
///
/// This is the belt to the field-name braces: an endpoint that echoes the key back in an
/// answer, or a header whose name nobody predicted, is caught here because the caller
/// hands over the secret material it knows about.
pub fn scrub_text(text: &str, secrets: &[&str]) -> String {
    let mut out = text.to_string();
    for secret in secrets {
        if secret.is_empty() {
            continue;
        }
        if out.contains(secret) {
            out = out.replace(secret, "<redacted:secret>");
        }
    }
    out
}

// ---------------------------------------------------------------------------------
// Canonical form and declared positions
// ---------------------------------------------------------------------------------

/// `value` with every declared position replaced by its stable placeholder.
fn normalized(value: &Value, sites: &[NormalizationSite]) -> Value {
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
pub fn differing_pointers(left: &Value, right: &Value) -> Vec<String> {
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
// Recording
// ---------------------------------------------------------------------------------

/// A request handed to the recorder, before it is canonicalised and redacted.
#[derive(Clone, Debug, PartialEq)]
pub struct RecordedRequestIn {
    pub method: String,
    pub path: String,
    pub header_names: Vec<String>,
    pub body: Value,
}

/// An answer handed to the recorder, before it is redacted.
#[derive(Clone, Debug, PartialEq)]
pub struct RecordedResponseIn {
    pub status: u16,
    pub header_names: Vec<String>,
    /// The body exactly as it arrived. A known secret in it is scrubbed on the way in.
    pub body: String,
    pub framing: ResponseFraming,
    pub usage: Option<Usage>,
    pub failure: Option<RecordedFailure>,
    pub attempts: Option<u32>,
}

/// Writes fixtures, one exchange at a time.
///
/// The recorder is the only place that decides what a fixture may contain: it drops
/// credential header names, drops credential body fields, scrubs known secrets out of the
/// answer, and refuses to write a file in which a secret it was told about still appears.
#[derive(Debug)]
pub struct FixtureRecorder {
    fixture: WireFixture,
    secrets: Vec<String>,
    next_sequence: u32,
}

impl FixtureRecorder {
    pub fn new(
        fixture_id: impl Into<String>,
        provider_protocol: impl Into<String>,
        provider_id: impl Into<String>,
        model_id: impl Into<String>,
        limits: Option<ModelLimits>,
    ) -> FixtureRecorder {
        FixtureRecorder {
            fixture: WireFixture {
                format_version: FIXTURE_FORMAT_VERSION,
                fixture_id: fixture_id.into(),
                provider_protocol: provider_protocol.into(),
                provider_id: provider_id.into(),
                model_id: model_id.into(),
                limits,
                capabilities: None,
                normalizations: Vec::new(),
                exchanges: Vec::new(),
            },
            secrets: Vec::new(),
            next_sequence: 1,
        }
    }

    /// Adds a secret the recorder must keep out of the file. An empty value is ignored.
    pub fn with_secret(mut self, secret: impl Into<String>) -> FixtureRecorder {
        let secret = secret.into();
        if !secret.is_empty() {
            self.secrets.push(secret);
        }
        self
    }

    /// Declares one position that may differ between the recording and a replay.
    pub fn declare_normalization(
        &mut self,
        pointer: impl Into<String>,
        kind: &str,
        reason: impl Into<String>,
    ) {
        let kind = match kind {
            "timestamp" => NormalizationKind::Timestamp,
            "id" => NormalizationKind::Id,
            "random" => NormalizationKind::Random,
            "counter" => NormalizationKind::Counter,
            other => panic!("{other:?} is not a normalization kind this build knows"),
        };
        self.fixture.normalizations.push(NormalizationSite {
            pointer: pointer.into(),
            kind,
            reason: reason.into(),
        });
    }

    /// Records one exchange and answers its 1-based sequence number.
    pub fn record(&mut self, request: RecordedRequestIn, response: RecordedResponseIn) -> u32 {
        let mut body = request.body;
        sanitize_body(&mut body);
        let canonical =
            WireFixture::canonical(&body).expect("a recorded request body must be canonical JSON");
        let raw_digest = pet_kernel::canonical::sha256_digest(canonical.as_bytes());
        let normalized_body = normalized(&body, &self.fixture.normalizations);
        let normalized_text = WireFixture::canonical(&normalized_body)
            .expect("a normalized request body must be canonical JSON");
        let body_digest = pet_kernel::canonical::sha256_digest(normalized_text.as_bytes());

        let secrets: Vec<&str> = self.secrets.iter().map(String::as_str).collect();
        let answer = scrub_text(&response.body, &secrets);
        let sequence = self.next_sequence;
        self.next_sequence += 1;
        self.fixture.exchanges.push(RecordedExchange {
            sequence,
            request: RecordedRequest {
                method: request.method,
                path: request.path,
                header_names: sanitize_header_names(&request.header_names),
                body,
                raw_digest,
                body_digest,
            },
            response: RecordedResponse {
                status: response.status,
                header_names: sanitize_header_names(&response.header_names),
                body_digest: pet_kernel::canonical::sha256_digest(answer.as_bytes()),
                body: answer,
                framing: response.framing,
                usage: response.usage,
                failure: response.failure,
                attempts: response.attempts,
            },
        });
        sequence
    }

    pub fn fixture(&self) -> &WireFixture {
        &self.fixture
    }

    /// Serialises the fixture, asserting that no declared secret survives.
    pub fn to_json(&self) -> Result<String, FixtureError> {
        let text =
            serde_json::to_string_pretty(&self.fixture).map_err(|error| FixtureError::Format {
                reason: error.to_string(),
            })?;
        for secret in &self.secrets {
            if text.contains(secret.as_str()) {
                return Err(FixtureError::SecretLeak {
                    detail: format!(
                        "the caller declared a value as secret and it still appears in the \
                         serialised fixture ({} bytes long). Nothing was written.",
                        secret.len()
                    ),
                });
            }
        }
        // The last line of defence, and the one that does not depend on the caller
        // having declared anything: a credential-shaped bearer token is refused even
        // when nobody said which value it was.
        if let Some(found) = credential_shaped(&text) {
            return Err(FixtureError::SecretLeak {
                detail: format!(
                    "the serialised fixture contains what looks like a credential ({found}). \
                     Nothing was written."
                ),
            });
        }
        Ok(text)
    }

    /// Writes the fixture, and returns what was written so a caller can assert on it.
    pub fn finish(mut self, path: &Path, secrets: &[&str]) -> Result<WireFixture, FixtureError> {
        for secret in secrets {
            if secret.is_empty() {
                continue;
            }
            self.secrets.push((*secret).to_string());
        }
        let text = self.to_json()?;
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(|error| FixtureError::Io {
                path: parent.to_path_buf(),
                reason: error.to_string(),
            })?;
        }
        std::fs::write(path, text.as_bytes()).map_err(|error| FixtureError::Io {
            path: path.to_path_buf(),
            reason: error.to_string(),
        })?;
        Ok(self.fixture)
    }
}

/// A credential shape a fixture must never contain, whatever the caller declared.
///
/// Deliberately narrow: `sk-` followed by 20 or more key-shaped characters, and any
/// `Bearer <token>` of the same length. A wider net would refuse its own prose.
fn credential_shaped(text: &str) -> Option<String> {
    for (index, _) in text.match_indices("sk-") {
        let tail: String = text[index..]
            .chars()
            .filter(|c| c.is_ascii_alphanumeric() || *c == '-')
            .take(64)
            .collect();
        let body = &tail[3..];
        if body.len() >= 20 && body.chars().all(|c| c.is_ascii_alphanumeric() || c == '-') {
            return Some(format!("an `sk-` key of {} characters", body.len()));
        }
    }
    if let Some(index) = text.find("Bearer ") {
        let token: String = text[index + 7..]
            .chars()
            .take_while(|c| !c.is_whitespace() && *c != '"' && *c != '\\')
            .collect();
        if token.len() >= 20 {
            return Some(format!("a Bearer token of {} characters", token.len()));
        }
    }
    None
}

// ---------------------------------------------------------------------------------
// Replay
// ---------------------------------------------------------------------------------

/// What one protocol contributes to a replay: how a request is encoded, and how a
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

/// What one replay did, so a test can assert on the comparison rather than on prose.
#[derive(Clone, Debug, PartialEq)]
pub struct ReplayDecision {
    pub sequence: u32,
    /// Digest of the request this call made, normalized.
    pub request_digest: String,
    /// Digest of the recorded request it matched.
    pub recorded_digest: String,
    /// Whether the two canonical bodies were identical **before** normalization.
    pub byte_identical: bool,
    /// The declared positions that did differ, in the order they were declared.
    pub normalized_pointers_differing: Vec<String>,
    pub status: u16,
    pub usage: Option<Usage>,
}

struct ReplayState {
    /// Sequences already served, so a second identical request gets the second exchange
    /// rather than the first one twice.
    consumed: Vec<u32>,
    decisions: Vec<ReplayDecision>,
}

/// Answers from a fixture, and from nowhere else.
pub struct FixtureProvider {
    fixture: WireFixture,
    codec: Arc<dyn FixtureCodec>,
    state: Mutex<ReplayState>,
    calls: AtomicUsize,
}

impl fmt::Debug for FixtureProvider {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("FixtureProvider")
            .field("fixture", &self.fixture.fixture_id)
            .field("protocol", &self.fixture.provider_protocol)
            .field("calls", &self.calls.load(Ordering::SeqCst))
            .finish()
    }
}

impl FixtureProvider {
    /// Builds a replay. The fixture's protocol must be the codec's protocol: a body
    /// recorded by one protocol has no meaning under another.
    ///
    /// # Panics
    ///
    /// Panics when the two protocols disagree. That is a wiring mistake in the caller
    /// (a `main` that chose the wrong codec), and it cannot be reported as a provider
    /// error honestly — nothing was attempted. [`FixtureProvider::try_new`] is the same
    /// check without the panic, for a caller that has a place to print it.
    pub fn new(fixture: WireFixture, codec: Arc<dyn FixtureCodec>) -> FixtureProvider {
        FixtureProvider::try_new(fixture, codec)
            .expect("a fixture must be replayed by its own protocol")
    }

    pub fn try_new(
        fixture: WireFixture,
        codec: Arc<dyn FixtureCodec>,
    ) -> Result<FixtureProvider, FixtureError> {
        if fixture.provider_protocol != codec.protocol() {
            return Err(FixtureError::Protocol {
                declared: fixture.provider_protocol,
                codec: codec.protocol(),
            });
        }
        Ok(FixtureProvider {
            fixture,
            codec,
            state: Mutex::new(ReplayState {
                consumed: Vec::new(),
                decisions: Vec::new(),
            }),
            calls: AtomicUsize::new(0),
        })
    }

    pub fn fixture(&self) -> &WireFixture {
        &self.fixture
    }

    /// Every exchange served so far, in order.
    pub fn decisions(&self) -> Vec<ReplayDecision> {
        self.state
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

    /// The body this replay would match `request` against.
    pub fn encode_body(&self, request: &ProviderRequest) -> Value {
        self.codec.encode(request)
    }

    fn match_exchange(&self, body: &Value) -> MatchOutcome {
        let digest_sites = &self.fixture.normalizations;
        let digest = {
            let normalized_body = normalized(body, digest_sites);
            let text = WireFixture::canonical(&normalized_body)
                .expect("a replay body must be canonical JSON");
            pet_kernel::canonical::sha256_digest(text.as_bytes())
        };
        let canonical = WireFixture::canonical(body).expect("a replay body must be canonical JSON");
        let mut state = self
            .state
            .lock()
            .expect("the replay state is never held across awaits");
        for exchange in &self.fixture.exchanges {
            if exchange.request.body_digest != digest {
                continue;
            }
            if state.consumed.contains(&exchange.sequence) {
                continue;
            }
            let recorded = WireFixture::canonical(&exchange.request.body)
                .expect("a recorded body is canonical");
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

impl Provider for FixtureProvider {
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
            declared
                .image_input
                .unwrap_or(pet_kernel::ports::CapabilityState::Unknown),
            declared
                .tool_calling
                .unwrap_or(pet_kernel::ports::CapabilityState::Unknown),
            declared
                .thinking
                .unwrap_or(pet_kernel::ports::CapabilityState::Unknown),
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
            let body = self.codec.encode(&request);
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
                        .exchange(sequence)
                        .expect("the exchange this replay just matched");
                    self.state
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
                    return Err(self.miss_error(&request, &body, &digest, already_served, closest))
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
            let mut outcome = self
                .codec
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
        })
    }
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

impl FixtureProvider {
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

/// The exchanges one fixture records, as a `BTreeMap`-free convenience for a caller that
/// wants to look one up by sequence.
impl WireFixture {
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
