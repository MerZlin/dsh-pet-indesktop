//! The record side of provider replay: writes the fixture `provider_replay` reads.
//!
//! There are two capture points, and both write the same [`ReplayFixture`]:
//!
//! * [`ProviderRecorder`] wraps a live [`Provider`] and captures one [`ReplayAttempt`]
//!   per call, grouped by the request that carried it. A caller that retries a rate limit
//!   hands the recorder two calls with one request, and that request's entry carries both
//!   attempts; a turn that dispatches a tool and asks again hands it a second request,
//!   which becomes a second entry in the order it was made. What it writes is the
//!   canonical request digest (never the request), the answer events with their delta
//!   boundaries intact, the usage each call reported, and the faults it hit.
//! * [`WireRecorder`] records an exchange captured at the socket — the body the adapter
//!   sent, the bytes that came back, the status line, the framing and the reported
//!   usage — so a replay can hold the adapter to the bytes it actually put on the wire.
//!
//! The file path is the caller's, and [`ReplayFixture::write`] is the only place in the
//! crate that writes one. Nothing that could carry a credential is accepted: neither
//! recorder has a parameter for a header value or a cookie, credential-bearing header
//! names and body fields are dropped, and every recorded string passes through
//! [`pet_kernel::redact::redact_secrets`] — the one implementation the adapters already
//! use — before it can reach a file. A declared secret that still survives, or a
//! credential-shaped token nobody declared, stops the write instead of being written.

use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use pet_kernel::canonical::{canonicalize, sha256_digest};
use pet_kernel::ports::{
    BoxFut, ModelLimits, Provider, ProviderError, ProviderErrorClass, ProviderOutcome,
    ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::redact::redact_secrets;
use pet_kernel::CancelToken;
use serde_json::Value;

use crate::provider_replay::{
    normalized_body, operation_id_sites, replay_finish, NormalizationKind, NormalizationSite,
    RecordedExchange, RecordedFailure, RecordedRequest, RecordedResponse, ReplayAttempt,
    ReplayClock, ReplayFault, ReplayFixture, ReplayRequestMatch, ReplayRequestRecord,
    ReplayResponse, ResponseFraming, REPLAY_FIXTURE_MULTI_REQUEST_VERSION, REPLAY_FIXTURE_VERSION,
};

/// The status a rate limit arrives as. `crate::retry::classify_status` maps 429 to
/// `RateLimited`, which is the only failure a replay fault carries.
const RATE_LIMIT_STATUS: u16 = 429;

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
    "authorization",
    "proxy_authorization",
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
    "set_cookie",
];

/// The credential fields whose **presence** in a fixture means values were stored verbatim.
///
/// This is the read-side canary, deliberately narrower than [`CREDENTIAL_FIELDS`]: the
/// recorder drops every field in that list from a request body, while an answer may
/// legitimately carry an argument object with a key like `secret`. Only the keys that
/// name a credential container refuse a whole fixture.
pub(crate) fn is_stored_credential(key: &str) -> bool {
    matches!(
        normalize_field(key).as_str(),
        "authorization" | "proxy_authorization" | "api_key" | "apikey" | "cookie" | "set_cookie"
    )
}

fn normalize_field(key: &str) -> String {
    key.trim().to_ascii_lowercase().replace('-', "_")
}

fn is_credential_field(key: &str) -> bool {
    CREDENTIAL_FIELDS.contains(&normalize_field(key).as_str())
}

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
            map.retain(|key, _| !is_credential_field(key));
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

/// Replaces a declared secret, and any credential-shaped run, in a text.
fn scrub_text(text: &str, secrets: &[String]) -> String {
    let mut out = redact_secrets(text, "");
    for secret in secrets {
        out = redact_secrets(&out, secret);
    }
    out
}

/// Refuses a serialised fixture that still carries a credential.
///
/// The declared-secret check is exact: a caller that knows the value gets a refusal rather
/// than a record of it. The shape check is the backstop for a value nobody declared, and
/// it is the same recogniser the adapters use on an endpoint's error body.
fn ensure_writable(text: &str, secrets: &[String]) -> Result<(), RecordError> {
    if let Some(secret) = secrets
        .iter()
        .find(|secret| !secret.is_empty() && text.contains(secret.as_str()))
    {
        return Err(RecordError::Secret {
            detail: format!(
                "a declared secret of {} bytes still appears in the record; nothing was written",
                secret.len()
            ),
        });
    }
    if redact_secrets(text, "") != text {
        return Err(RecordError::Secret {
            detail: "the record contains a credential-shaped token and refuses to persist it; \
                     nothing was written"
                .to_string(),
        });
    }
    Ok(())
}

/// Why a recording could not be written.
#[derive(Debug)]
pub enum RecordError {
    /// The fixture could not be serialised at all.
    Json(String),
    /// The recorded calls are not something replay can answer.
    Unrepresentable(String),
    /// A credential still appears in what would be written. Nothing was written.
    Secret { detail: String },
    /// The fixture layer refused the record (its own validation, or the file system).
    Fixture(String),
}

impl fmt::Display for RecordError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Json(reason) => write!(formatter, "the record could not be serialised: {reason}"),
            Self::Unrepresentable(reason) => {
                write!(formatter, "this recording cannot be replayed: {reason}")
            }
            Self::Secret { detail } => {
                write!(formatter, "refusing to write this record: {detail}")
            }
            Self::Fixture(reason) => {
                write!(formatter, "the replay fixture refused the record: {reason}")
            }
        }
    }
}

impl std::error::Error for RecordError {}

#[derive(Default)]
struct RecordState {
    /// The requests of this turn, in the order they first appeared.
    ///
    /// A call whose digest equals the last entry's is another attempt of that request
    /// (the transport's retry); anything else starts a new entry.
    requests: Vec<RecordedRequestEntry>,
    refusal: Option<String>,
}

struct RecordedRequestEntry {
    digest: String,
    /// The digest positions this request declared: the loop-minted tool call ids.
    sites: Vec<NormalizationSite>,
    attempts: Vec<ReplayAttempt>,
}

/// Records a live provider's calls into one replay fixture.
///
/// One `stream` call is one attempt, and attempts are grouped by the request that carried
/// them. Requests keep the order the turn made them in, so a turn that dispatches a tool
/// and asks again records two entries and replays request *n* with answer *n*. A call that
/// replay cannot express (a failure that is not a 429, or a fault that had already emitted
/// events) refuses the whole write rather than producing a record that would replay as
/// something else.
pub struct ProviderRecorder<P> {
    inner: P,
    path: PathBuf,
    fixture_id: String,
    protocol: String,
    clock: ReplayClock,
    secrets: Vec<String>,
    /// The workspace root whose textual occurrences the request digest normalizes.
    workspace_root: String,
    state: Mutex<RecordState>,
}

impl<P: Provider> ProviderRecorder<P> {
    pub fn new(
        inner: P,
        path: &Path,
        fixture_id: impl Into<String>,
        provider_protocol: impl Into<String>,
    ) -> ProviderRecorder<P> {
        ProviderRecorder {
            inner,
            path: path.to_path_buf(),
            fixture_id: fixture_id.into(),
            protocol: provider_protocol.into(),
            clock: ReplayClock::default(),
            secrets: Vec::new(),
            workspace_root: String::new(),
            state: Mutex::new(RecordState::default()),
        }
    }

    /// Declares a value that must not reach the file. An empty value is ignored.
    pub fn with_secret(mut self, secret: impl Into<String>) -> ProviderRecorder<P> {
        let secret = secret.into();
        if !secret.is_empty() {
            self.secrets.push(secret);
        }
        self
    }

    /// Treats this workspace root as a declared normalization of the request digest.
    ///
    /// A request's system prompt names the absolute workspace path, so the strict digest
    /// would make the fixture replayable only in the checkout it was recorded in. The CLI
    /// sets this for `--record`; the kernel default (empty) keeps the old digest.
    pub fn with_workspace_root(mut self, workspace_root: impl Into<String>) -> ProviderRecorder<P> {
        self.workspace_root = workspace_root.into();
        self
    }

    /// Records the clock the replay should start from and advance by.
    ///
    /// The recorder never reads a clock of its own: a fixture that states the virtual
    /// time it was taken at replays the same way on any machine.
    pub fn with_clock(mut self, clock: ReplayClock) -> ProviderRecorder<P> {
        self.clock = clock;
        self
    }

    /// Writes the fixture and returns what was written.
    ///
    /// Borrows rather than consumes so a caller that keeps the recorder inside an `Arc`
    /// (the CLI, wrapping a boxed provider) can finish after the turn it recorded. The
    /// state lock is the same one `stream` writes through, so a finish racing a call
    /// still sees one consistent list of requests.
    ///
    /// One request is written as the version-2 shape it always was — `requestMatch` plus
    /// `responses`/`retryResponses` — so every fixture recorded before multi-request
    /// support keeps its exact meaning and bytes. Several requests are written as
    /// version 3, whose `requests[]` states each digest in order; a second request is
    /// never folded into the first one's attempts.
    pub fn finish(&self) -> Result<ReplayFixture, RecordError> {
        let state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if let Some(reason) = &state.refusal {
            return Err(RecordError::Unrepresentable(reason.clone()));
        }
        if state.requests.is_empty() {
            return Err(RecordError::Unrepresentable(
                "no provider call was recorded, so there is no request to match".to_string(),
            ));
        }
        if state.requests.iter().any(|entry| {
            entry
                .attempts
                .iter()
                .any(|attempt| Self::carries_secret(&self.secrets, attempt))
        }) {
            return Err(RecordError::Secret {
                detail: "a declared secret survives in the recorded deltas once they are \
                         joined; nothing was written"
                    .to_string(),
            });
        }
        let sites = merge_sites(&state.requests);
        let multi = state.requests.len() > 1;
        let mut fixture = ReplayFixture {
            format_version: if multi {
                REPLAY_FIXTURE_MULTI_REQUEST_VERSION
            } else {
                REPLAY_FIXTURE_VERSION
            },
            fixture_id: self.fixture_id.clone(),
            provider_protocol: self.protocol.clone(),
            request_match: None,
            responses: Vec::new(),
            usage: Vec::new(),
            faults: Vec::new(),
            clock: self.clock.clone(),
            retry_responses: Vec::new(),
            provider_id: self.inner.provider_id().to_string(),
            model_id: self.inner.default_model_id().to_string(),
            limits: self.inner.model_limits(),
            // What the live provider declared, so the replay's loop asks the same
            // question of the same capabilities (and therefore builds the same request).
            capabilities: self.inner.model_capabilities().map(|capabilities| {
                serde_json::json!({
                    "imageInput": capabilities.image_input.as_str(),
                    "toolCalling": capabilities.tool_calling.as_str(),
                    "thinking": capabilities.thinking.as_str(),
                })
            }),
            normalizations: sites,
            exchanges: Vec::new(),
            requests: Vec::new(),
        };
        if multi {
            fixture.requests = state
                .requests
                .iter()
                .map(|entry| ReplayRequestRecord {
                    request_match: ReplayRequestMatch {
                        canonical_digest: entry.digest.clone(),
                    },
                    attempts: entry.attempts.clone(),
                })
                .collect();
        } else {
            let entry = &state.requests[0];
            fixture.request_match = Some(ReplayRequestMatch {
                canonical_digest: entry.digest.clone(),
            });
            let first = entry.attempts.first();
            fixture.responses = first
                .map(|attempt| attempt.responses.clone())
                .unwrap_or_default();
            fixture.usage = first
                .and_then(|attempt| attempt.usage.clone())
                .into_iter()
                .collect();
            fixture.faults = first
                .and_then(|attempt| attempt.fault.clone())
                .into_iter()
                .collect();
            fixture.retry_responses = if entry.attempts.len() > 1 {
                entry.attempts.clone()
            } else {
                Vec::new()
            };
        }
        let json = serde_json::to_string_pretty(&fixture)
            .map_err(|error| RecordError::Json(error.to_string()))?;
        ensure_writable(&json, &self.secrets)?;
        fixture
            .write(&self.path)
            .map_err(|error| RecordError::Fixture(error.to_string()))?;
        Ok(fixture)
    }

    fn absorb(
        &self,
        digest: String,
        sites: Vec<NormalizationSite>,
        events: Vec<ReplayResponse>,
        pruned_tool_calls: usize,
        observed: Option<Usage>,
        result: &Result<ProviderOutcome, ProviderError>,
    ) {
        let mut responses: Vec<ReplayResponse> = events
            .into_iter()
            .map(|event| self.scrub_response(event))
            .collect();
        let (usage, fault, refusal) = match result {
            Ok(outcome) => {
                responses.push(ReplayResponse::Complete {
                    finish_reason: replay_finish(outcome.finish_reason),
                    pruned_tool_calls: (pruned_tool_calls > 0).then_some(pruned_tool_calls),
                });
                (Some(outcome.usage.clone()), None, None)
            }
            Err(error) => match error.class {
                ProviderErrorClass::RateLimited => {
                    let usage = observed.or_else(|| error.observed_usage.as_deref().cloned());
                    let fault = ReplayFault {
                        status: RATE_LIMIT_STATUS,
                        retry_after_ms: None,
                        message: self.scrub(&error.message),
                    };
                    let refusal = if responses.is_empty() && usage.is_none() {
                        None
                    } else {
                        Some(
                            "the rate-limited call had already emitted events or usage; a \
                             replayed fault carries neither, so the record would not be the \
                             call"
                                .to_string(),
                        )
                    };
                    (usage, Some(fault), refusal)
                }
                other => (
                    None,
                    None,
                    Some(format!(
                        "the call failed with {other:?} ({message:?}), and replay expresses a \
                         failure only as a 429 fault; nothing was written",
                        message = error.message
                    )),
                ),
            },
        };
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if state.refusal.is_some() {
            return;
        }
        if let Some(reason) = refusal {
            state.refusal = Some(reason);
            return;
        }
        let attempt = ReplayAttempt {
            responses,
            usage,
            fault,
        };
        // The same request again is the transport's next attempt at it.
        let repeat = state
            .requests
            .last()
            .is_some_and(|entry| entry.digest == digest);
        if repeat {
            let entry = state
                .requests
                .last_mut()
                .expect("the last request was just observed");
            entry.attempts.push(attempt);
            for site in sites {
                if !entry
                    .sites
                    .iter()
                    .any(|known| known.pointer == site.pointer)
                {
                    entry.sites.push(site);
                }
            }
        } else {
            state.requests.push(RecordedRequestEntry {
                digest,
                sites,
                attempts: vec![attempt],
            });
        }
    }

    fn scrub(&self, text: &str) -> String {
        scrub_text(text, &self.secrets)
    }

    fn scrub_response(&self, response: ReplayResponse) -> ReplayResponse {
        match response {
            ReplayResponse::Text { delta } => ReplayResponse::Text {
                delta: self.scrub(&delta),
            },
            ReplayResponse::Reasoning { delta } => ReplayResponse::Reasoning {
                delta: self.scrub(&delta),
            },
            ReplayResponse::ToolCall { name, arguments } => ReplayResponse::ToolCall {
                name: self.scrub(&name),
                arguments: self.scrub_value(arguments),
            },
            other => other,
        }
    }

    fn scrub_value(&self, value: Value) -> Value {
        match value {
            Value::String(text) => Value::String(self.scrub(&text)),
            Value::Array(items) => Value::Array(
                items
                    .into_iter()
                    .map(|item| self.scrub_value(item))
                    .collect(),
            ),
            Value::Object(fields) => Value::Object(
                fields
                    .into_iter()
                    .map(|(key, value)| (key, self.scrub_value(value)))
                    .collect(),
            ),
            other => other,
        }
    }

    /// Whether a secret appears in the deltas of one attempt **once they are joined**,
    /// which is how a sink would see them. Redaction runs per delta, so a credential
    /// split across two deltas is only visible here.
    fn carries_secret(secrets: &[String], attempt: &ReplayAttempt) -> bool {
        let mut text = String::new();
        for response in &attempt.responses {
            match response {
                ReplayResponse::Text { delta } | ReplayResponse::Reasoning { delta } => {
                    text.push_str(delta);
                }
                _ => {}
            }
        }
        secrets.iter().any(|secret| text.contains(secret.as_str()))
    }
}

/// The union of every entry's declared digest positions, in the order first seen.
///
/// A position keeps one reason: the entries that carry the same pointer describe the same
/// minting rule, so the first statement of it is the fixture's statement.
fn merge_sites(entries: &[RecordedRequestEntry]) -> Vec<NormalizationSite> {
    let mut sites: Vec<NormalizationSite> = Vec::new();
    for entry in entries {
        for site in &entry.sites {
            if !sites.iter().any(|known| known.pointer == site.pointer) {
                sites.push(site.clone());
            }
        }
    }
    sites
}

struct CaptureSink<'a> {
    inner: &'a mut dyn ProviderSink,
    events: Vec<ReplayResponse>,
    usage: Option<Usage>,
    pruned_tool_calls: usize,
}

impl ProviderSink for CaptureSink<'_> {
    fn on_text(&mut self, delta: &str) {
        self.events.push(ReplayResponse::Text {
            delta: delta.to_string(),
        });
        self.inner.on_text(delta);
    }

    fn on_reasoning(&mut self, delta: &str) {
        self.events.push(ReplayResponse::Reasoning {
            delta: delta.to_string(),
        });
        self.inner.on_reasoning(delta);
    }

    fn on_tool_call(&mut self, draft: ToolCallDraft) {
        self.events.push(ReplayResponse::ToolCall {
            name: draft.tool_name.clone(),
            arguments: draft.arguments.clone(),
        });
        self.inner.on_tool_call(draft);
    }

    fn on_usage(&mut self, usage: Usage) {
        self.usage = Some(usage.clone());
        self.inner.on_usage(usage);
    }

    fn on_pruned_tool_calls(&mut self, count: usize) {
        self.pruned_tool_calls += count;
        self.inner.on_pruned_tool_calls(count);
    }

    fn on_wire_event(&mut self) {
        self.inner.on_wire_event();
    }
}

impl<P: Provider> Provider for ProviderRecorder<P> {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        self.inner.model_limits()
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            // The loop mints a fresh operation id for every tool call, so the request that
            // answers a tool result carries an id this run only knows. Those positions are
            // declared here — and written into the fixture with their reason — instead of
            // binding the digest to one run.
            let sites = operation_id_sites(&request);
            let digest =
                ReplayFixture::request_digest_with_sites(&request, &self.workspace_root, &sites)
                    .map_err(|error| {
                        ProviderError::new(ProviderErrorClass::Internal, format!("record: {error}"))
                    })?;
            let mut capture = CaptureSink {
                inner: sink,
                events: Vec::new(),
                usage: None,
                pruned_tool_calls: 0,
            };
            let result = self.inner.stream(request, &mut capture, cancel).await;
            let CaptureSink {
                events,
                usage,
                pruned_tool_calls,
                ..
            } = capture;
            self.absorb(digest, sites, events, pruned_tool_calls, usage, &result);
            result
        })
    }
}

// ---------------------------------------------------------------------------------
// Wire capture
// ---------------------------------------------------------------------------------

/// A request handed to the wire recorder, before it is canonicalised and redacted.
#[derive(Clone, Debug, PartialEq)]
pub struct RecordedRequestIn {
    pub method: String,
    pub path: String,
    pub header_names: Vec<String>,
    pub body: Value,
}

/// An answer handed to the wire recorder, before it is redacted.
#[derive(Clone, Debug, PartialEq)]
pub struct RecordedResponseIn {
    pub status: u16,
    pub header_names: Vec<String>,
    /// The body exactly as it arrived. A credential in it is scrubbed on the way in.
    pub body: String,
    pub framing: ResponseFraming,
    pub usage: Option<Usage>,
    pub failure: Option<RecordedFailure>,
    pub attempts: Option<u32>,
}

/// Records exchanges captured at the socket, one at a time.
///
/// The recorder is the only place that decides what a wire fixture may contain: it drops
/// credential header names, drops credential body fields, scrubs known secrets and
/// credential-shaped runs out of the answer, and refuses to write a file in which a
/// secret it was told about still appears.
#[derive(Debug)]
pub struct WireRecorder {
    fixture: ReplayFixture,
    secrets: Vec<String>,
    next_sequence: u32,
}

impl WireRecorder {
    pub fn new(
        fixture_id: impl Into<String>,
        provider_protocol: impl Into<String>,
        provider_id: impl Into<String>,
        model_id: impl Into<String>,
        limits: Option<ModelLimits>,
    ) -> WireRecorder {
        WireRecorder {
            fixture: ReplayFixture {
                format_version: REPLAY_FIXTURE_VERSION,
                fixture_id: fixture_id.into(),
                provider_protocol: provider_protocol.into(),
                request_match: None,
                responses: Vec::new(),
                usage: Vec::new(),
                faults: Vec::new(),
                clock: ReplayClock::default(),
                retry_responses: Vec::new(),
                provider_id: provider_id.into(),
                model_id: model_id.into(),
                limits,
                capabilities: None,
                normalizations: Vec::new(),
                exchanges: Vec::new(),
                requests: Vec::new(),
            },
            secrets: Vec::new(),
            next_sequence: 1,
        }
    }

    /// Adds a secret the recorder must keep out of the file. An empty value is ignored.
    pub fn with_secret(mut self, secret: impl Into<String>) -> WireRecorder {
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
        kind: NormalizationKind,
        reason: impl Into<String>,
    ) {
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
            canonicalize(&body).expect("a recorded request body must be canonical JSON");
        let raw_digest = sha256_digest(canonical.as_bytes());
        let normalized = normalized_body(&body, &self.fixture.normalizations);
        let normalized_text =
            canonicalize(&normalized).expect("a normalized request body must be canonical JSON");
        let body_digest = sha256_digest(normalized_text.as_bytes());

        let answer = scrub_text(&response.body, &self.secrets);
        let failure = response.failure.map(|failure| RecordedFailure {
            class: failure.class,
            stage: failure.stage,
            message: scrub_text(&failure.message, &self.secrets),
        });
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
                body_digest: sha256_digest(answer.as_bytes()),
                body: answer,
                framing: response.framing,
                usage: response.usage,
                failure,
                attempts: response.attempts,
            },
        });
        sequence
    }

    pub fn fixture(&self) -> &ReplayFixture {
        &self.fixture
    }

    /// Writes the fixture, and returns what was written.
    pub fn finish(mut self, path: &Path, secrets: &[&str]) -> Result<ReplayFixture, RecordError> {
        for secret in secrets {
            if secret.is_empty() {
                continue;
            }
            self.secrets.push((*secret).to_string());
        }
        let json = serde_json::to_string_pretty(&self.fixture)
            .map_err(|error| RecordError::Json(error.to_string()))?;
        ensure_writable(&json, &self.secrets)?;
        self.fixture
            .write(path)
            .map_err(|error| RecordError::Fixture(error.to_string()))?;
        Ok(self.fixture)
    }
}
