//! A real Gemini **GenerateContent** provider (`POST {base}/models/{model}:…`, SSE).
//!
//! ## What this module owns, and what it borrows
//!
//! It owns *what GenerateContent means*: where a system prompt goes, how a tool call is
//! paired when it carries no id, which `finishReason` is an answer, and how the endpoint's
//! token counts fold. Everything that is a property of the *call* rather than of the vendor
//! is borrowed, not re-implemented:
//!
//! * the attempt ledger and the caller's two bounds — [`crate::transport`] (`AttemptBudget`,
//!   `exchange`, `deadline_error`);
//! * HTTP status → class, `Retry-After` and backoff — [`crate::retry`];
//! * SSE framing (which bytes form an event) — [`crate::sse`];
//! * the shape of a refusal — [`crate::fault::StreamFault`];
//! * the tool-name encoding that makes a contract identifier a legal function name, the
//!   bounded error-body read, and the redaction every error text passes through —
//!   [`crate::openai`].
//!
//! ## Three facts this protocol states differently from the other two
//!
//! 1. **The finish reason is not the terminator and not the turn kind.** A response that
//!    carries function calls still says `finishReason: "STOP"`, and there is no
//!    `message_stop`-style event: the body's end plus a stated `finishReason` is what proves
//!    the answer complete. So a tool round is decided by *what the parts contain*, and a
//!    body that ends without a `finishReason` is a transport failure.
//! 2. **A tool call has no id.** Pairing is by the declared function name, which is why the
//!    encoder keeps an `id → wire name` map while it walks the history: a `functionResponse`
//!    that names anything else answers nothing. An id the map cannot place is refused rather
//!    than guessed.
//! 3. **`promptTokenCount` is already the whole prompt.** `cachedContentTokenCount` is
//!    reported *beside* it as a subset, so adding them would claim a prompt nobody sent. That
//!    is the opposite of the Messages protocol, where the reported input is the uncached
//!    remainder and the cache counts are added. The two folds are each tested in their own
//!    wire file; a shared "usage fold" would have to pick one and be wrong for the other.
//!
//! ## Capabilities are declared, never inferred
//!
//! Window, tool calling, image input, thinking and streaming are five **declarations**
//! ([`GeminiConfig`]). Nothing here reads the model id — a model *name* is not a capability
//! source, and the recorded-wire file carries a static guard that says so. An undeclared
//! capability keeps the behaviour the other adapters have (tools sent, pictures sent, answer
//! streamed); only an explicit [`CapabilityState::Unsupported`] narrows the wire, and each
//! narrowing has its own consumer: `tools` off the body, an image refusal before the request
//! is sent, and `:generateContent` instead of `:streamGenerateContent`.
//!
//! ## The replay chain (P1-22): a `thoughtSignature` is recorded, then handed back
//!
//! A thinking model's parts carry `thought: true` and, on the tool-continuation path, a
//! `thoughtSignature`. The kernel's `ChatMessage` has no field for it, so the material lives
//! in the adapter's own [`crate::replay::ReplayStore`]:
//!
//! * thought parts are decoded into `reasoning` (the fact is not lost);
//! * a part's `thoughtSignature` is recorded against this provider's own scope as a
//!   `Block::OpaqueSignature` — the producer `pet-kernel/src/event.rs` had no
//!   implementation of before this;
//! * the **next** request to the same `(provider, model)` puts each signature back on the
//!   `functionCall` part it arrived with, in order, which is the only shape the endpoint
//!   accepts for a continuation;
//! * a request to a different scope replays nothing and states why
//!   (`replayPolicy: never_replay_across_provider`).
//!
//! What this adapter still does not do is *ask* for thoughts (`thinkingConfig` with a
//! non-zero budget is never written), so [`GeminiThinking::capability`] no longer claims the
//! model reasons: it reports `Unknown`, and the dialect fact ("`do not think` can be
//! spelled") stays on `reasoning_downgrade_support()`.

use std::collections::BTreeMap;
use std::fmt;
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::ports::{
    BoxFut, CapabilityState, ChatMessage, FinishReason, ModelCapabilities, ModelLimits, Provider,
    ProviderError, ProviderErrorClass, ProviderOutcome, ProviderRequest, ProviderSink, Role,
    ToolCallDraft, Usage, UsageSource, USAGE_MISSING_PROVIDER_DID_NOT_REPORT,
};
use pet_kernel::CancelToken;

use crate::anthropic::BACKGROUND_NOTE_PREFIX;
use crate::fault::StreamFault;
use crate::openai::{
    redact_secrets, wire_tool_name, wire_tool_names, BodyCut, MAX_ERROR_BODY_BYTES,
    UNDECLARED_TOOL_PREFIX,
};
use crate::replay::{CapturedSignature, ReplayStore, SignatureShape};
use crate::retry::{classify_failure, AttemptFailure};
use crate::sse::{Frame, FrameReader, LineBuffer, StreamBounds};
use crate::transport::{
    deadline_error, exchange, sleep_until, staged_failure, with_observed_usage, AttemptBudget,
    NO_ATTEMPT_ALLOWED,
};

/// The API version this adapter speaks, as a path segment.
///
/// Pinned, not discovered: the version in the path is what the endpoint uses to decide which
/// of its own behaviours it applies, so a build that changes it silently changes the protocol.
pub const GEMINI_API_VERSION: &str = "v1beta";

/// The method suffix that makes a response a stream rather than one JSON object.
///
/// GenerateContent has no `stream: true` field: the method name *is* the switch, and
/// `alt=sse` is what makes the streamed form Server-Sent Events instead of a JSON array.
pub const STREAM_METHOD: &str = "streamGenerateContent?alt=sse";
pub const WHOLE_METHOD: &str = "generateContent";

/// How one endpoint spells "do not think on this request".
///
/// The field is a property of the endpoint's dialect, so it is declared and read from the
/// wire builder — never inferred from a model name.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum GeminiThinking {
    /// Nothing is declared. No `thinkingConfig` is written either way: the endpoint keeps its
    /// own default, and this adapter reports that it does not know whether a downgrade can be
    /// expressed.
    #[default]
    Unspecified,
    /// This endpoint accepts `generationConfig.thinkingConfig.thinkingBudget: 0`.
    BudgetZeroSpelled,
    /// This endpoint has no such field. No placeholder is written, because a field the
    /// endpoint ignores is not a downgrade.
    Unsupported,
}

impl GeminiThinking {
    /// What this adapter may claim to the loop about the model's reasoning.
    ///
    /// `Supported` would promise that thoughts reach the answer, and this adapter never
    /// writes `thinkingConfig` to ask for them (it only ever writes the *downgrade*, when a
    /// caller declares one): a turn booked as "reasoning enabled" would describe a request
    /// that carried no such field. `Unknown` is the honest answer for both dialects that
    /// merely *could* spell something; only a caller's own `Unsupported` narrows it.
    pub fn capability(self) -> CapabilityState {
        match self {
            GeminiThinking::Unspecified => CapabilityState::Unknown,
            GeminiThinking::BudgetZeroSpelled => CapabilityState::Unknown,
            GeminiThinking::Unsupported => CapabilityState::Unsupported,
        }
    }

    /// Whether "do not think" can be **spelled on this wire**, which is a different question
    /// from whether the model reasons and has a different consumer
    /// ([`pet_kernel::ports::Provider::reasoning_downgrade_support`]).
    pub fn downgrade_capability(self) -> CapabilityState {
        match self {
            GeminiThinking::Unspecified => CapabilityState::Unknown,
            GeminiThinking::BudgetZeroSpelled => CapabilityState::Supported,
            GeminiThinking::Unsupported => CapabilityState::Unsupported,
        }
    }
}

#[derive(Clone, PartialEq, Eq)]
pub struct GeminiConfig {
    /// The **versioned** API root, e.g. `https://generativelanguage.googleapis.com/v1beta`.
    /// The endpoint is `{base_url}/models/{model}:{method}`, the same shape the other two
    /// adapters use for their own paths.
    pub base_url: String,
    pub model_id: String,
    /// Name of the environment variable holding the key. The value is read at construction
    /// and never stored in this struct.
    pub api_key_env: String,
    /// Whole-request HTTP timeout in milliseconds. `0` (the default) means no
    /// whole-request timeout: a live stream is bounded by the loop's stream-idle
    /// watchdog and explicit turn wall clock, never by a hidden client total timeout.
    pub request_timeout_ms: u64,
    /// The model's declared window facts. There is no default: a request built from an
    /// invented window is the failure this type exists to prevent.
    pub limits: ModelLimits,
    pub max_stream_line_bytes: u64,
    pub max_stream_bytes: u64,
    /// The declared capabilities. The two window fields are always this config's own, so the
    /// capability object cannot disagree with them.
    pub capabilities: ModelCapabilities,
    /// Whether this endpoint can stream at all. `Unsupported` switches the request to the
    /// other *method*, whose answer is one JSON object — slower, and not a failure.
    pub streaming: CapabilityState,
    /// How this endpoint spells "do not think".
    pub thinking: GeminiThinking,
}

impl GeminiConfig {
    pub fn new(base_url: &str, model_id: &str, limits: ModelLimits) -> GeminiConfig {
        GeminiConfig {
            base_url: base_url.trim_end_matches('/').to_string(),
            model_id: model_id.to_string(),
            api_key_env: "GEMINI_API_KEY".to_string(),
            request_timeout_ms: 0,
            limits,
            max_stream_line_bytes: crate::openai::DEFAULT_MAX_STREAM_LINE_BYTES,
            max_stream_bytes: crate::openai::DEFAULT_MAX_STREAM_BYTES,
            capabilities: ModelCapabilities::from_limits(limits),
            streaming: CapabilityState::Unknown,
            thinking: GeminiThinking::default(),
        }
    }

    /// States what the run resolved, for the capabilities that are not the wire dialect.
    ///
    /// `thinking` is taken from the declared dialect, not from `capabilities.thinking`: the
    /// dialect is the thing that decides whether a downgrade can be *expressed*, and one
    /// fact with two sources is one fact too many.
    pub fn with_capabilities(mut self, capabilities: ModelCapabilities) -> GeminiConfig {
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            capabilities.image_input,
            capabilities.tool_calling,
            self.thinking.capability(),
        );
        self
    }

    pub fn with_images(mut self, state: CapabilityState) -> GeminiConfig {
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            state,
            self.capabilities.tool_calling,
            self.thinking.capability(),
        );
        self
    }

    pub fn with_tools(mut self, state: CapabilityState) -> GeminiConfig {
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            self.capabilities.image_input,
            state,
            self.thinking.capability(),
        );
        self
    }

    pub fn with_thinking(mut self, thinking: GeminiThinking) -> GeminiConfig {
        self.thinking = thinking;
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            self.capabilities.image_input,
            self.capabilities.tool_calling,
            thinking.capability(),
        );
        self
    }

    pub fn with_streaming(mut self, state: CapabilityState) -> GeminiConfig {
        self.streaming = state;
        self
    }

    /// Whether a request may ask this endpoint to stream.
    fn streams(&self) -> bool {
        !matches!(self.streaming, CapabilityState::Unsupported)
    }
}

/// Custom `Debug` so an accidental `{:?}` cannot leak the key.
impl fmt::Debug for GeminiConfig {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("GeminiConfig")
            .field("base_url", &self.base_url)
            .field("model_id", &self.model_id)
            .field("api_key_env", &self.api_key_env)
            .field("request_timeout_ms", &self.request_timeout_ms)
            .field("context_window", &self.limits.context_window)
            .field("max_output_tokens", &self.limits.max_output_tokens)
            .field("capabilities", &self.capabilities)
            .field("streaming", &self.streaming)
            .field("thinking", &self.thinking)
            .field("api_key", &"<redacted>")
            .finish()
    }
}

#[derive(Clone)]
pub struct GeminiProvider {
    client: reqwest::Client,
    config: GeminiConfig,
    api_key: String,
    provider_id: String,
    refresh_request: Option<fn(&mut ProviderRequest) -> bool>,
    /// The `thoughtSignature`s this endpoint handed back, shared so two providers can be
    /// compared (a turn that switches vendor must reach the "not replayed" decision, not an
    /// empty store): `crate::replay`.
    replay: Arc<ReplayStore>,
}

impl fmt::Debug for GeminiProvider {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("GeminiProvider")
            .field("config", &self.config)
            .field("provider_id", &self.provider_id)
            .finish()
    }
}

impl GeminiProvider {
    /// Installs the caller's per-attempt re-read.
    ///
    /// The hook's answer is a fact: `true` says this request now carries material re-read
    /// from live authority for this attempt, which is what makes the body re-encoded and
    /// what forbids the transport from replaying it on its own; `false` says nothing live
    /// changed, so the call keeps the body it already encoded.
    pub fn with_request_refresh(mut self, refresh: fn(&mut ProviderRequest) -> bool) -> Self {
        self.refresh_request = Some(refresh);
        self
    }

    /// Builds a provider from the environment. `None` when the key is absent: a provider
    /// without credentials must not exist as a half-working object that fails at call time.
    pub fn from_env(config: GeminiConfig) -> Option<GeminiProvider> {
        let api_key = std::env::var(&config.api_key_env).ok()?;
        if api_key.trim().is_empty() {
            return None;
        }
        GeminiProvider::build(config, api_key)
    }

    /// For tests and local gateways that hand the key over directly. The key stays in memory.
    pub fn with_key(config: GeminiConfig, api_key: &str) -> Option<GeminiProvider> {
        if api_key.trim().is_empty() {
            return None;
        }
        GeminiProvider::build(config, api_key.to_string())
    }

    fn build(config: GeminiConfig, api_key: String) -> Option<GeminiProvider> {
        let timeout = std::time::Duration::from_millis(config.request_timeout_ms);
        let client = crate::transport::model_client(timeout)?;
        Some(GeminiProvider {
            client,
            provider_id: format!("gemini:{}", config.model_id),
            config,
            api_key,
            refresh_request: None,
            replay: Arc::new(ReplayStore::new()),
        })
    }

    /// Makes this provider see the same signature store as another one.
    pub fn with_shared_replay(mut self, replay: Arc<ReplayStore>) -> GeminiProvider {
        self.replay = replay;
        self
    }

    /// The signatures this endpoint handed back, as `Block::OpaqueSignature` records.
    pub fn opaque_signature_blocks(&self) -> Vec<pet_kernel::Block> {
        self.replay.recorded()
    }

    /// Every signature this provider refused to replay, each with its reason.
    pub fn withheld_signatures(&self) -> Vec<crate::replay::WithheldSignature> {
        self.replay.withheld()
    }

    /// The provider scope a signature minted here belongs to: this adapter's own identity
    /// string plus the model the wire names.
    fn scope(&self) -> pet_kernel::ProviderScope {
        pet_kernel::ProviderScope {
            provider_id: self.provider_id.clone(),
            model_id: self.config.model_id.clone(),
        }
    }

    /// Records the signatures this answer carried, against this provider's own scope.
    ///
    /// After a successful `finish` only: a body that ended without stating why it stopped is
    /// not an answer, and its fragments must not become replayable material.
    fn record_signatures(&self, state: &ResponseState) {
        let scope = self.scope();
        for (shape, reasoning) in state.captured_signatures() {
            self.replay.record(&scope, shape, &reasoning);
        }
    }

    /// Which captured signatures this request may carry, and why any may not.
    fn replay_for(&self, request: &ProviderRequest) -> Vec<CapturedSignature> {
        let scope = self.scope();
        let plan = self.replay.plan(&scope);
        if plan.is_empty() {
            return Vec::new();
        }
        if !request.reasoning_enabled
            && matches!(self.config.thinking, GeminiThinking::BudgetZeroSpelled)
        {
            for captured in &plan.replay {
                self.replay.withhold_placement(
                    &scope,
                    captured.shape(),
                    format!(
                        "a {} was not replayed because this request asks the endpoint to think \
                         no further (`thinkingBudget: 0`); a signed part beside that field is a \
                         contradiction the endpoint refuses",
                        captured.shape().label()
                    ),
                );
            }
            return Vec::new();
        }
        let last_model = request
            .messages
            .iter()
            .rposition(|message| message.role == Role::Assistant);
        let calls = last_model
            .map(|index| request.messages[index].tool_calls.len())
            .unwrap_or(0);
        let mut kept: Vec<CapturedSignature> = Vec::new();
        for captured in plan.replay {
            if !matches!(captured.shape(), SignatureShape::ThoughtSignature { .. }) {
                self.replay.withhold_placement(
                    &scope,
                    captured.shape(),
                    format!(
                        "a {} was not replayed because GenerateContent has no part that carries \
                         it: the shape belongs to another protocol, and re-spelling it here \
                         would be a signature the endpoint must refuse",
                        captured.shape().label()
                    ),
                );
                continue;
            }
            if calls == 0 {
                self.replay.withhold_placement(
                    &scope,
                    captured.shape(),
                    "a thought_signature was not replayed because the last model turn in this \
                     history asks for no function call: the signature travels on the call part \
                     it was minted with, and there is no such part here"
                        .to_string(),
                );
                continue;
            }
            if kept.len() >= calls {
                // Placement is positional, so a signature with no call part to sit on would
                // have to borrow another call's. Refusing by name beats a signature on the
                // wrong call.
                self.replay.withhold_placement(
                    &scope,
                    captured.shape(),
                    format!(
                        "a thought_signature was not replayed because the model turn carries \
                         {calls} function call part(s) and {} signature(s) arrived: this wire \
                         attaches a signature to the part it was minted with, and pairing by \
                         position past the end would give a call someone else's signature",
                        kept.len() + 1
                    ),
                );
                continue;
            }
            kept.push(captured);
        }
        kept
    }

    fn endpoint(&self) -> String {
        let method = if self.config.streams() {
            STREAM_METHOD
        } else {
            WHOLE_METHOD
        };
        format!(
            "{}/models/{}:{method}",
            self.config.base_url, self.config.model_id
        )
    }

    /// One request body, or the reason this conversation cannot be expressed.
    ///
    /// The `Err` side is not decoration: a history whose first turn is the model's, a tool
    /// result whose call is not in this history, or stored arguments that are not a JSON
    /// object have no GenerateContent spelling at all, and sending a *silently cleaned*
    /// version would change what the model is answering.
    fn body(&self, request: &ProviderRequest) -> Result<Value, String> {
        let (system, contents) = encode_conversation(&request.messages, &self.replay_for(request))?;
        let mut generation = json!({"maxOutputTokens": request.max_tokens});
        if !request.reasoning_enabled {
            match self.config.thinking {
                GeminiThinking::BudgetZeroSpelled => {
                    generation["thinkingConfig"] = json!({"thinkingBudget": 0});
                }
                // No declared spelling: writing a placeholder the endpoint ignores would be
                // claiming a downgrade that did not happen.
                GeminiThinking::Unspecified | GeminiThinking::Unsupported => {}
            }
        }
        let mut body = json!({
            "contents": contents,
            "generationConfig": generation,
        });
        if let Some(system) = system {
            body["systemInstruction"] = json!({"parts": [{"text": system}]});
        }
        if self.config.capabilities.tools_allowed() && !request.tools.is_empty() {
            body["tools"] = json!([{
                "functionDeclarations": request
                    .tools
                    .iter()
                    .map(|tool| {
                        json!({
                            "name": wire_tool_name(&tool.name),
                            "description": tool.description,
                            "parameters": tool.parameters,
                        })
                    })
                    .collect::<Vec<_>>(),
            }]);
        }
        Ok(body)
    }

    /// The **only** place this adapter builds a `ProviderError`, so redaction cannot be
    /// forgotten at one exit while being applied at the others.
    fn failed(&self, class: ProviderErrorClass, text: impl Into<String>) -> ProviderError {
        ProviderError::new(class, redact_secrets(&text.into(), &self.api_key))
    }

    fn failed_at(
        &self,
        class: ProviderErrorClass,
        stage: pet_kernel::ports::ProviderErrorStage,
        observed: &Usage,
        attempts: u32,
        text: impl Into<String>,
    ) -> ProviderError {
        crate::transport::failed_at(&self.api_key, class, stage, observed, attempts, text)
    }

    fn prepare_post(
        &self,
        target: reqwest::Url,
        body: &Value,
    ) -> Result<reqwest::Request, ProviderError> {
        self.client
            .post(target)
            // The key travels in a header, never in the URL: a query string key ends up in
            // every access log between here and the endpoint.
            .header("x-goog-api-key", &self.api_key)
            .header("content-type", "application/json")
            .header(
                "accept",
                if self.config.streams() {
                    "text/event-stream"
                } else {
                    "application/json"
                },
            )
            .json(body)
            .build()
            .map_err(|error| {
                self.failed(
                    ProviderErrorClass::Internal,
                    error.without_url().to_string(),
                )
            })
    }

    async fn post_once(
        &self,
        request: reqwest::Request,
    ) -> Result<reqwest::Response, AttemptFailure> {
        use pet_kernel::ports::ProviderErrorStage;
        let response = self
            .client
            .execute(request)
            .await
            .map_err(crate::transport::send_failure)?;
        let status = response.status();
        if status.is_success() || status.is_redirection() {
            return Ok(response);
        }
        crate::transport::record_header_failure();
        // The header is copied out before the body read takes the response; the
        // classification itself waits for the body, where a quota or content
        // condition is the only thing that can override the status.
        let retry_after = response
            .headers()
            .get(reqwest::header::RETRY_AFTER)
            .and_then(|value| value.to_str().ok())
            .map(str::to_owned);
        let (raw, cut) = crate::openai::read_error_body(response).await;
        let text = String::from_utf8_lossy(&raw);
        let verdict = classify_failure(status.as_u16(), retry_after.as_deref(), &text);
        let mut message = staged_failure(
            ProviderErrorStage::Header,
            crate::openai::provider_failure_message(status.as_u16(), &text, &self.api_key),
        );
        match cut {
            Some(BodyCut::AtBound) => message.push_str(&format!(
                " (this error body was truncated at {MAX_ERROR_BODY_BYTES} bytes: the rest \
                 of it was not read)"
            )),
            Some(BodyCut::Incomplete) => message.push_str(
                " (the endpoint's error body did not finish arriving: the text above is only \
                 part of it)",
            ),
            None => {}
        }
        Err(AttemptFailure {
            class: verdict.class,
            retry_after: verdict.retry_after,
            message,
            stage: ProviderErrorStage::Header,
        })
    }

    /// The response's own refusal as this attempt's error, carrying what was already seen.
    fn refuse(&self, fault: StreamFault, observed: &Usage, attempts: u32) -> ProviderError {
        self.failed_at(
            fault.class,
            fault.stage,
            observed,
            attempts,
            with_observed_usage(fault.message, observed),
        )
    }
}

impl Provider for GeminiProvider {
    fn provider_id(&self) -> &str {
        &self.provider_id
    }

    fn default_model_id(&self) -> &str {
        &self.config.model_id
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.config.limits)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(self.config.capabilities)
    }

    fn reasoning_downgrade_support(&self) -> CapabilityState {
        self.config.thinking.downgrade_capability()
    }

    fn dispatch_accounting(&self) -> pet_kernel::ports::DispatchAccounting {
        pet_kernel::ports::DispatchAccounting::PerDispatch
    }

    fn stream<'a>(
        &'a self,
        mut request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            let _ = pet_kernel::ports::ATTEMPT_LEDGER.try_with(|ledger| ledger.enter_transport());
            use pet_kernel::ports::ProviderErrorStage;
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            if request.model_id.trim().is_empty() {
                return Err(self.failed(
                    ProviderErrorClass::Internal,
                    "no model id for this request: pass --model <id> (or set the model in \
                     the product config)",
                ));
            }
            // A picture this model is declared **unable** to take is refused by name. The
            // alternative — dropping it — would let the model answer about a file it never
            // received.
            if self.config.capabilities.image_input == CapabilityState::Unsupported {
                if let Some(message) = request
                    .messages
                    .iter()
                    .find(|message| !message.images.is_empty())
                {
                    return Err(self.failed(
                        ProviderErrorClass::Internal,
                        format!(
                            "this model is declared unable to take image input, and one {:?} \
                             message carries {} image part(s): the request was not sent rather \
                             than sent without the picture (declare `imageInput: supported` if \
                             this endpoint does take them)",
                            message.role,
                            message.images.len()
                        ),
                    ));
                }
            }
            let encode = |request: &ProviderRequest| {
                self.body(request).map_err(|reason| {
                    format!(
                        "this conversation cannot be encoded for {GEMINI_API_VERSION}: {reason}"
                    )
                })
            };
            let body = if self.refresh_request.is_none() {
                Some(
                    encode(&request)
                        .map_err(|reason| self.failed(ProviderErrorClass::Internal, reason))?,
                )
            } else {
                None
            };
            let wire_to_internal =
                wire_tool_names(request.tools.iter().map(|tool| tool.name.as_str()));

            let Some(mut budget) =
                AttemptBudget::plan(request.attempts_remaining, request.deadline_ms)
            else {
                return Err(self.failed(ProviderErrorClass::Internal, NO_ATTEMPT_ALLOWED));
            };
            let deadline = budget.deadline();
            // Construction is not an attempt (I2): the body is built before the attempt is
            // claimed, so an encoder that refuses spends nothing and keeps its own stage. A
            // call with no hook encodes once; only a body re-read for this attempt — or the
            // first one after that stopped being live — is encoded again
            // (`crate::transport::Bodies`).
            let mut bodies = crate::transport::Bodies::new(body);
            let response = exchange(
                &self.api_key,
                &mut budget,
                &cancel,
                &self.endpoint(),
                |redirect| {
                    bodies
                        .prepare(&mut request, self.refresh_request, encode, redirect)
                        .map_err(|reason| self.failed(ProviderErrorClass::Internal, reason))
                },
                |target, body| self.prepare_post(target, body),
                |request| self.post_once(request),
            )
            .await?;

            let mut state = ResponseState {
                style: if self.config.streams() {
                    Style::Streamed
                } else {
                    Style::Whole
                },
                wire_to_internal,
                ..ResponseState::default()
            };

            if !self.config.streams() {
                // The whole-answer path: one bounded read, the same decoder, the same
                // refusals. A declared non-streaming endpoint is slower, not broken.
                let mut body_bytes = Vec::new();
                let mut response = response;
                loop {
                    let next = tokio::select! {
                        biased;
                        _ = cancel.cancelled() => {
                            return Err(ProviderError::cancelled().with_attempts(budget.made()));
                        }
                        _ = sleep_until(deadline) => {
                            return Err(deadline_error(
                                &self.api_key,
                                budget.deadline_ms(),
                                &Usage::default(),
                                budget.made(),
                            ))
                        }
                        item = response.chunk() => item,
                    };
                    let chunk = match next {
                        Ok(Some(chunk)) => chunk,
                        Ok(None) => break,
                        Err(error) => {
                            return Err(self.failed_at(
                                ProviderErrorClass::Transport,
                                ProviderErrorStage::Stream,
                                &Usage::default(),
                                budget.made(),
                                staged_failure(ProviderErrorStage::Stream, error.to_string()),
                            ))
                        }
                    };
                    body_bytes.extend_from_slice(&chunk);
                    if body_bytes.len() as u64 > self.config.max_stream_bytes {
                        return Err(self.failed_at(
                            ProviderErrorClass::Protocol,
                            ProviderErrorStage::Protocol,
                            &Usage::default(),
                            budget.made(),
                            staged_failure(
                                ProviderErrorStage::Protocol,
                                format!(
                                    "the endpoint sent more than {} byte(s) for one answer; the \
                                     harness refuses to buffer past `maxStreamBytes`",
                                    self.config.max_stream_bytes
                                ),
                            ),
                        ));
                    }
                }
                let value: Value = serde_json::from_slice(&body_bytes).map_err(|error| {
                    self.failed_at(
                        ProviderErrorClass::Protocol,
                        ProviderErrorStage::Protocol,
                        &Usage::default(),
                        budget.made(),
                        staged_failure(
                            ProviderErrorStage::Protocol,
                            format!(
                                "the endpoint declared a whole JSON answer but the body is not \
                                 JSON: {error}"
                            ),
                        ),
                    )
                })?;
                state.apply(&value, sink);
                let observed = state.usage();
                let mut outcome = state
                    .finish(sink, true)
                    .map_err(|fault| self.refuse(fault, &observed, budget.made()))?;
                outcome.attempts = budget.made();
                self.record_signatures(&state);
                return Ok(outcome);
            }

            // The streamed path. Three bounds, three questions — the same three every adapter
            // enforces, because they are about the endpoint rather than the vendor. The
            // bookkeeping lives in the SSE layer once; each adapter names only its own state.
            let mut response = response;
            let mut frames = FrameReader::new();
            let mut buffer = LineBuffer::new(StreamBounds {
                line: self.config.max_stream_line_bytes,
                response: self.config.max_stream_bytes,
            });
            loop {
                let next = tokio::select! {
                    biased;
                    _ = cancel.cancelled() => {
                        return Err(ProviderError::cancelled()
                            .with_observed_usage(&state.usage())
                            .with_attempts(budget.made()));
                    }
                    _ = sleep_until(deadline) => {
                        let observed = state.usage();
                        return Err(deadline_error(
                            &self.api_key,
                            budget.deadline_ms(),
                            &observed,
                            budget.made(),
                        ));
                    }
                    item = response.chunk() => item,
                };
                let chunk = match next {
                    Ok(Some(chunk)) => chunk,
                    Ok(None) => break,
                    Err(error) => {
                        let observed = state.usage();
                        return Err(self.failed_at(
                            ProviderErrorClass::Transport,
                            ProviderErrorStage::Stream,
                            &observed,
                            budget.made(),
                            with_observed_usage(
                                staged_failure(ProviderErrorStage::Stream, error.to_string()),
                                &observed,
                            ),
                        ));
                    }
                };
                if let Err(hit) = buffer.push(&chunk) {
                    let observed = state.usage();
                    return Err(self.failed_at(
                        hit.class(),
                        hit.stage(),
                        &observed,
                        budget.made(),
                        staged_failure(hit.stage(), hit.refusal()),
                    ));
                }
                while let Some(line) = buffer.next_line() {
                    absorb_event(&mut frames, &mut state, sink, &line);
                    if let Err(hit) = buffer.check_event(&frames) {
                        let observed = state.usage();
                        return Err(self.failed_at(
                            hit.class(),
                            hit.stage(),
                            &observed,
                            budget.made(),
                            staged_failure(hit.stage(), hit.refusal()),
                        ));
                    }
                }
                if let Err(hit) = buffer.check_tail() {
                    let observed = state.usage();
                    return Err(self.failed_at(
                        hit.class(),
                        hit.stage(),
                        &observed,
                        budget.made(),
                        staged_failure(hit.stage(), hit.refusal()),
                    ));
                }
            }
            if let Some(rest) = buffer.take_rest() {
                absorb_event(&mut frames, &mut state, sink, &rest);
            }
            // There is no terminator event in this protocol: the body's end is where the
            // reader stops, and `finish` is what decides whether a stated `finishReason`
            // made the answer complete.
            let observed = state.usage();
            let mut outcome = state
                .finish(sink, true)
                .map_err(|fault| self.refuse(fault, &observed, budget.made()))?;
            outcome.attempts = budget.made();
            self.record_signatures(&state);
            Ok(outcome)
        })
    }
}

// ---------------------------------------------------------------------------
// Encoding: our history → GenerateContent
// ---------------------------------------------------------------------------

/// One step of the conversation under construction, so adjacent turns of the same role can
/// be merged.
///
/// The merge is not cosmetic: every `functionResponse` must sit in a turn of its own role
/// after the `functionCall` it answers, and two user turns in a row would put a second user
/// turn between a call and its answers.
#[derive(Default)]
struct Turns {
    turns: Vec<(bool, Vec<Value>)>,
}

impl Turns {
    fn push(&mut self, user: bool, parts: Vec<Value>) {
        if parts.is_empty() {
            return;
        }
        if let Some((last_user, last_parts)) = self.turns.last_mut() {
            if *last_user == user {
                last_parts.extend(parts);
                return;
            }
        }
        self.turns.push((user, parts));
    }

    fn finish(self) -> Vec<Value> {
        self.turns
            .into_iter()
            .map(|(user, parts)| {
                json!({
                    "role": if user { "user" } else { "model" },
                    "parts": parts,
                })
            })
            .collect()
    }
}

fn text_part(text: &str) -> Value {
    json!({"text": text})
}

fn image_part(image: &pet_kernel::ports::ImagePart) -> Value {
    json!({
        "inlineData": {
            "mimeType": image.mime,
            "data": image.data_base64,
        },
    })
}

/// The `systemInstruction` plus the turn array, or the reason there is no such pair.
///
/// `call_names` is filled while the assistant turns are walked and read while the tool
/// results are: this wire pairs a result by function **name**, and the name lives on the
/// call, not on the result.
fn encode_conversation(
    messages: &[ChatMessage],
    replay: &[CapturedSignature],
) -> Result<(Option<String>, Vec<Value>), String> {
    let mut system: Vec<&str> = Vec::new();
    let mut turns = Turns::default();
    let mut call_names: BTreeMap<String, String> = BTreeMap::new();
    let mut leading = true;
    for message in messages {
        match message.role {
            Role::System => {
                if message.text.trim().is_empty() {
                    continue;
                }
                if leading {
                    system.push(message.text.as_str());
                } else {
                    // There is one `systemInstruction` and it applies to the whole request,
                    // so a note the harness added *between* turns travels as a user turn
                    // that states where it came from. Dropping it would lose context the
                    // harness decided to add.
                    turns.push(
                        true,
                        vec![text_part(&format!(
                            "{BACKGROUND_NOTE_PREFIX}{}",
                            message.text
                        ))],
                    );
                }
                continue;
            }
            Role::User => {
                leading = false;
                let mut parts: Vec<Value> = Vec::new();
                if !message.text.is_empty() {
                    parts.push(text_part(&message.text));
                }
                for image in &message.images {
                    parts.push(image_part(image));
                }
                turns.push(true, parts);
            }
            Role::Assistant => {
                leading = false;
                if !message.images.is_empty() {
                    return Err(
                        "an assistant turn carries an image part; this adapter cannot express \
                         that and will not drop the picture silently"
                            .to_string(),
                    );
                }
                let mut parts: Vec<Value> = Vec::new();
                if !message.text.is_empty() {
                    parts.push(text_part(&message.text));
                }
                for call in &message.tool_calls {
                    let args: Value = serde_json::from_str(&call.arguments).map_err(|error| {
                        format!(
                            "tool call {:?} ({}): its stored arguments are not JSON \
                                 ({error}); the protocol requires an object here",
                            call.id, call.name
                        )
                    })?;
                    if !args.is_object() {
                        return Err(format!(
                            "tool call {:?} ({}): its stored arguments are not a JSON object",
                            call.id, call.name
                        ));
                    }
                    let wire_name = wire_tool_name(&call.name);
                    call_names.insert(call.id.clone(), wire_name.clone());
                    // No id is written: this protocol pairs a result with its call by the
                    // declared function name, and an id it does not use would be a second
                    // pairing rule this adapter cannot keep true.
                    parts.push(json!({
                        "functionCall": {"name": wire_name, "args": args},
                    }));
                }
                turns.push(false, parts);
            }
            Role::Tool => {
                leading = false;
                if message.tool_call_id.is_empty() {
                    return Err(
                        "a tool result carries no call id: this wire pairs a result with its \
                         call by function name, so a result that names no call cannot be placed"
                            .to_string(),
                    );
                }
                if !message.images.is_empty() {
                    return Err(
                        "a tool result carries an image part; this adapter cannot express that \
                         and will not drop it silently"
                            .to_string(),
                    );
                }
                let Some(name) = call_names.get(&message.tool_call_id) else {
                    return Err(format!(
                        "tool result {:?}: its call is not in this history, so the function \
                         name this wire pairs on is unknown; guessing a name would attach the \
                         output to the wrong call",
                        message.tool_call_id
                    ));
                };
                turns.push(
                    true,
                    vec![json!({
                        "functionResponse": {
                            "name": name,
                            "response": {"result": message.text},
                        },
                    })],
                );
            }
        }
    }
    if let Some((false, _)) = turns.turns.first() {
        return Err(
            "the conversation starts with the model's turn; the first turn must be the \
             user's. Sending it as-is would be refused by the endpoint with a message about \
             the whole request"
                .to_string(),
        );
    }
    if turns.turns.is_empty() {
        return Err("the conversation has no turn that can be sent".to_string());
    }
    if !replay.is_empty() {
        // A `thoughtSignature` travels on the part it was minted with, so it goes back onto
        // the `functionCall` parts of the last model turn, in the order the signatures
        // arrived. `replay_for` has already refused the cases where that mapping is not
        // one-to-one, so the two rules cannot disagree here.
        let target = turns.turns.iter().rposition(|(user, parts)| {
            !*user && parts.iter().any(|part| part.get("functionCall").is_some())
        });
        let Some(index) = target else {
            return Err(
                "a signature was ready to replay but this conversation has no model turn that \
                 asks for a function call: the signature sits on the call part it was minted \
                 with, and there is no such part to give it back to"
                    .to_string(),
            );
        };
        let slots: Vec<usize> = turns.turns[index]
            .1
            .iter()
            .enumerate()
            .filter(|(_, part)| part.get("functionCall").is_some())
            .map(|(at, _)| at)
            .collect();
        for (captured, at) in replay.iter().zip(slots) {
            if let SignatureShape::ThoughtSignature { signature } = captured.shape() {
                turns.turns[index].1[at]["thoughtSignature"] = Value::String(signature.clone());
            }
        }
    }
    let system = if system.is_empty() {
        None
    } else {
        Some(system.join("\n\n"))
    };
    Ok((system, turns.finish()))
}

// ---------------------------------------------------------------------------
// Decoding: GenerateContent → our message
// ---------------------------------------------------------------------------

/// Which half of the protocol produced this state, so the same decoder serves both.
#[derive(Clone, Copy, Default, PartialEq, Eq)]
enum Style {
    /// `:streamGenerateContent?alt=sse`, one event at a time.
    #[default]
    Streamed,
    /// `:generateContent`, one whole JSON answer.
    Whole,
}

/// One `functionCall` part, as it arrived. Arguments are validated at `finish`, so a
/// truncated or malformed payload is one refusal about the whole answer rather than half a
/// call handed to the loop.
struct Call {
    wire_name: String,
    args: Option<Value>,
}

#[derive(Default)]
struct ResponseState {
    style: Style,
    text: String,
    reasoning: String,
    calls: Vec<Call>,
    /// The `thoughtSignature`s this answer carried, in part order. Order is the pairing rule
    /// on this wire: a signature sits on the part it was minted with, so the n-th one belongs
    /// to the n-th call part on the way back.
    signatures: Vec<(SignatureShape, String)>,
    finish: Option<String>,
    prompt_tokens: Option<u64>,
    candidate_tokens: Option<u64>,
    cached: Option<u64>,
    thoughts: Option<u64>,
    /// The endpoint's own usage objects, verbatim.
    raw_usage: Vec<Value>,
    /// `promptFeedback.blockReason`: the endpoint refused the *prompt* before answering.
    block_reason: Option<String>,
    /// A sticky refusal caused by the response's own bytes.
    fault: Option<String>,
    wire_to_internal: BTreeMap<String, String>,
}

impl ResponseState {
    fn refuse(&mut self, reason: impl Into<String>) {
        if self.fault.is_none() {
            self.fault = Some(reason.into());
        }
    }

    /// The usage this answer reports, folded so that "the whole prompt" keeps meaning what
    /// [`Usage`] means.
    ///
    /// `promptTokenCount` is already the whole prompt — the cached part is reported beside
    /// it (`cachedContentTokenCount`) as a subset — so the two are **not** added: summing
    /// them would claim a prompt bigger than the one that was sent, and every later cache hit
    /// rate would be divided by that number. This is the opposite of the Messages protocol,
    /// where the reported input is the uncached remainder. The generated side *is* summed
    /// (`candidatesTokenCount` + `thoughtsTokenCount`), because the endpoint bills thoughts
    /// separately and its own `totalTokenCount` adds them.
    fn usage(&self) -> Usage {
        let any = self.prompt_tokens.is_some()
            || self.candidate_tokens.is_some()
            || self.cached.is_some()
            || self.thoughts.is_some();
        if !any {
            return Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT);
        }
        let source = match self.style {
            Style::Streamed => UsageSource::ProviderStreamFinal,
            Style::Whole => UsageSource::ProviderReported,
        };
        let generated = self.candidate_tokens.unwrap_or(0) + self.thoughts.unwrap_or(0);
        let mut usage = Usage::reported(self.prompt_tokens.unwrap_or(0), generated)
            .with_cached(self.cached)
            .with_reasoning(self.thoughts)
            .with_source(source);
        if !self.raw_usage.is_empty() {
            usage = usage.with_raw(Value::Array(self.raw_usage.clone()));
        }
        usage
    }

    fn absorb_usage(&mut self, usage: &Value) {
        if !usage.is_object() {
            return;
        }
        self.raw_usage.push(usage.clone());
        if let Some(value) = usage.get("promptTokenCount").and_then(Value::as_u64) {
            self.prompt_tokens = Some(value);
        }
        if let Some(value) = usage.get("candidatesTokenCount").and_then(Value::as_u64) {
            self.candidate_tokens = Some(value);
        }
        if let Some(value) = usage.get("cachedContentTokenCount").and_then(Value::as_u64) {
            self.cached = Some(value);
        }
        if let Some(value) = usage.get("thoughtsTokenCount").and_then(Value::as_u64) {
            self.thoughts = Some(value);
        }
    }

    /// Applies one decoded `GenerateContentResponse` (a whole answer or one SSE event).
    fn apply(&mut self, value: &Value, sink: &mut dyn ProviderSink) {
        if let Some(error) = value.get("error") {
            // Some endpoints report a refusal inside a `200`.
            let code = error.get("code").and_then(Value::as_u64).unwrap_or(0);
            let status = error
                .get("status")
                .and_then(Value::as_str)
                .unwrap_or("error");
            let message = error
                .get("message")
                .and_then(Value::as_str)
                .unwrap_or("no message");
            self.refuse(format!(
                "the endpoint reported an error inside the response: {status} ({code}): \
                 {message}"
            ));
            return;
        }
        if let Some(reason) = value
            .get("promptFeedback")
            .and_then(|feedback| feedback.get("blockReason"))
            .and_then(Value::as_str)
        {
            self.block_reason = Some(reason.to_string());
        }
        if let Some(usage) = value.get("usageMetadata") {
            self.absorb_usage(usage);
        }
        let Some(candidates) = value.get("candidates").and_then(Value::as_array) else {
            return;
        };
        if candidates.len() > 1 {
            // Several candidates are alternative answers. This adapter asked for one, and
            // picking one of them would be choosing the model's answer for it.
            self.refuse(format!(
                "the response carried {} candidates; this adapter asks for one answer and \
                 cannot choose between alternatives",
                candidates.len()
            ));
            return;
        }
        for candidate in candidates {
            self.apply_candidate(candidate, sink);
        }
    }

    fn apply_candidate(&mut self, candidate: &Value, sink: &mut dyn ProviderSink) {
        if let Some(reason) = candidate.get("finishReason").and_then(Value::as_str) {
            // A chunk that has not finished yet may state `FINISH_REASON_UNSPECIFIED`
            // explicitly; treating that as an answer's end would end it on its first chunk.
            if reason != "FINISH_REASON_UNSPECIFIED" {
                self.finish = Some(reason.to_string());
            }
        }
        let Some(parts) = candidate
            .get("content")
            .and_then(|content| content.get("parts"))
            .and_then(Value::as_array)
        else {
            return;
        };
        for part in parts {
            self.apply_part(part, sink);
        }
    }

    /// The signatures this answer carried, in part order.
    fn captured_signatures(&self) -> Vec<(SignatureShape, String)> {
        self.signatures.clone()
    }

    fn apply_part(&mut self, part: &Value, sink: &mut dyn ProviderSink) {
        let thought = part
            .get("thought")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        // A signature is a property of the part it rides on, so it is read before the part's
        // own content decides what kind of part it is. Empty means the endpoint explained
        // nothing, and nothing is what gets recorded.
        if let Some(signature) = part.get("thoughtSignature").and_then(Value::as_str) {
            if !signature.is_empty() {
                let text = part
                    .get("text")
                    .and_then(Value::as_str)
                    .filter(|_| thought)
                    .unwrap_or("")
                    .to_string();
                self.signatures.push((
                    SignatureShape::ThoughtSignature {
                        signature: signature.to_string(),
                    },
                    text,
                ));
            }
        }
        if let Some(text) = part.get("text").and_then(Value::as_str) {
            if text.is_empty() {
                return;
            }
            if thought {
                self.reasoning.push_str(text);
                sink.on_reasoning(text);
            } else {
                self.text.push_str(text);
                sink.on_text(text);
            }
            return;
        }
        if let Some(call) = part.get("functionCall") {
            let wire_name = call
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            if wire_name.is_empty() {
                self.refuse(
                    "a functionCall part carries no name; the call could not be paired with \
                     its result",
                );
                return;
            }
            self.calls.push(Call {
                wire_name,
                args: call.get("args").cloned(),
            });
            return;
        }
        // Anything else could carry answer content this adapter cannot represent, so it is
        // named rather than dropped (`inlineData`, `executableCode`, `codeExecutionResult`,
        // and whatever the protocol adds next).
        let kinds = part
            .as_object()
            .map(|object| object.keys().cloned().collect::<Vec<_>>().join(", "))
            .unwrap_or_else(|| "not an object".to_string());
        self.refuse(format!(
            "the response carried a part this adapter does not know: {kinds} (protocol \
             version {GEMINI_API_VERSION})"
        ));
    }

    /// The whole answer, or the reason there is none.
    fn finish(
        &mut self,
        sink: &mut dyn ProviderSink,
        require_terminator: bool,
    ) -> Result<ProviderOutcome, StreamFault> {
        if let Some(fault) = self.fault.take() {
            return Err(StreamFault::protocol(fault));
        }
        if require_terminator && self.finish.is_none() && self.block_reason.is_none() {
            return Err(StreamFault::transport(
                "the response body ended before the endpoint said why it stopped \
                 (`finishReason` never arrived); a body that ends mid-stream cannot prove its \
                 parts were complete, so nothing from it is used",
            ));
        }
        let finish_reason = self.finish_reason()?;
        let truncated = finish_reason == FinishReason::Length;
        let mut accepted: Vec<ToolCallDraft> = Vec::new();
        let mut unreadable: Vec<String> = Vec::new();
        for call in &self.calls {
            let tool_name = match self.wire_to_internal.get(&call.wire_name).cloned() {
                Some(internal) => internal,
                // A name the model invented: nothing is registered under this prefix, so
                // nothing is dispatched and the loop records a visible "unknown tool".
                None => format!("{UNDECLARED_TOOL_PREFIX}{}", call.wire_name),
            };
            let arguments = match &call.args {
                None => Ok(json!({})),
                Some(args) if args.is_object() => Ok(args.clone()),
                Some(args) => Err(format!(
                    "arguments are not a JSON object; received: {}",
                    crate::sse::excerpt(&args.to_string())
                )),
            };
            match arguments {
                Ok(arguments) => accepted.push(ToolCallDraft {
                    call_index: accepted.len() as u32,
                    tool_name,
                    arguments,
                }),
                Err(reason) => unreadable.push(format!("tool call {tool_name:?}: {reason}")),
            }
        }
        if !unreadable.is_empty() {
            if !truncated {
                return Err(StreamFault::malformed_call(unreadable.join("; ")));
            }
            // A declared truncation is not a protocol failure, but a pruned call is still
            // something that happened: name it rather than dropping it silently.
            sink.on_pruned_tool_calls(unreadable.len());
            for reason in &unreadable {
                eprintln!("pet-providers: pruned under finishReason=MAX_TOKENS: {reason}");
            }
        }
        for draft in &accepted {
            sink.on_tool_call(draft.clone());
        }
        let usage = self.usage();
        sink.on_usage(usage.clone());
        Ok(ProviderOutcome {
            finish_reason,
            usage,
            text: std::mem::take(&mut self.text),
            reasoning: std::mem::take(&mut self.reasoning),
            tool_calls: accepted,
            attempts: 1,
        })
    }

    /// Which of our finish reasons this response's own words mean.
    ///
    /// The endpoint's `finishReason` describes *why generation stopped*, not what the answer
    /// was: a response carrying function calls says `STOP` like any other. The turn is a tool
    /// round because of what its parts contain.
    fn finish_reason(&self) -> Result<FinishReason, StreamFault> {
        let killed = |reason: &str| -> Option<FinishReason> {
            match reason {
                "SAFETY" | "PROHIBITED_CONTENT" | "BLOCKLIST" | "SPII" | "RECITATION"
                | "IMAGE_SAFETY" | "LANGUAGE" => Some(FinishReason::ContentFilter),
                _ => None,
            }
        };
        if let Some(reason) = &self.block_reason {
            // The *prompt* was refused. There is no answer, and saying so as a content filter
            // keeps the turn from looking like an empty successful one.
            return Ok(killed(reason).unwrap_or(FinishReason::ContentFilter));
        }
        let Some(reason) = self.finish.as_deref() else {
            return Err(StreamFault::protocol(
                "the response carried no `finishReason`: why it stopped is part of the answer, \
                 and a tool call set whose completeness is unstated must not be dispatched",
            ));
        };
        match reason {
            // A malformed call is the model's own output, not the endpoint's verdict, so it
            // is the one fault a turn may retry once.
            "MALFORMED_FUNCTION_CALL" => Err(StreamFault::malformed_call(
                "the endpoint stopped with `MALFORMED_FUNCTION_CALL`: the model produced a \
                 function call that could not be parsed, so there is no call set to dispatch",
            )),
            "STOP" | "MAX_TOKENS" => {
                if !self.calls.is_empty() {
                    return Ok(FinishReason::ToolUse);
                }
                Ok(if reason == "MAX_TOKENS" {
                    FinishReason::Length
                } else {
                    FinishReason::Stop
                })
            }
            other => match killed(other) {
                Some(reason) => Ok(reason),
                None => Err(StreamFault::protocol(format!(
                    "the endpoint stopped with {other:?}, which this adapter does not know \
                     (protocol version {GEMINI_API_VERSION})"
                ))),
            },
        }
    }
}

/// Feeds one SSE line to the state.
fn absorb_event(
    frames: &mut FrameReader,
    state: &mut ResponseState,
    sink: &mut dyn ProviderSink,
    line: &str,
) {
    let frame = frames.feed(line);
    if frame.is_valid_chunk() {
        // The one sentence every adapter reports identically: a valid chunk
        // arrived. See [`crate::sse::Frame::is_valid_chunk`] for what counts.
        sink.on_wire_event();
    }
    match frame {
        Frame::Nothing => {}
        Frame::Terminated { .. } => {
            // This protocol has no literal terminator; a reader that reports one is a reader
            // misconfigured by a future edit, and saying so beats ignoring it.
            state.refuse("the stream carried a literal terminator this protocol does not use");
        }
        Frame::Payload(payload) => match serde_json::from_str::<Value>(&payload) {
            Ok(value) => state.apply(&value, sink),
            Err(_) => state.refuse(format!(
                "an event payload is not a JSON value: {}",
                crate::sse::excerpt(&payload)
            )),
        },
        Frame::Malformed(reason) => state.refuse(reason),
    }
}

/// The exact JSON body a request will use. Exposed so the wire contract can be asserted
/// without a network call.
pub fn request_body_for_test(
    provider: &GeminiProvider,
    request: &ProviderRequest,
) -> Result<Value, String> {
    provider.body(request)
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::ports::WireToolCall;

    fn limits() -> ModelLimits {
        ModelLimits {
            context_window: 1_048_576,
            max_output_tokens: 8_192,
        }
    }

    fn base() -> GeminiProvider {
        GeminiProvider::with_key(
            GeminiConfig::new(
                "https://api.example.invalid/v1beta",
                "loopback-model",
                limits(),
            ),
            "not-a-real-key",
        )
        .expect("provider")
    }

    fn request(messages: Vec<ChatMessage>) -> ProviderRequest {
        ProviderRequest {
            request_id: "request:unit".to_string(),
            provider_id: "gemini:loopback-model".to_string(),
            model_id: "loopback-model".to_string(),
            messages,
            tools: vec![],
            max_tokens: 256,
            reasoning_enabled: true,
            attempts_remaining: u32::MAX,
            deadline_ms: None,
        }
    }

    fn body(provider: &GeminiProvider, request: &ProviderRequest) -> Value {
        request_body_for_test(provider, request).expect("the request is expressible")
    }

    #[test]
    fn the_endpoint_names_the_model_and_the_method() {
        assert_eq!(
            base().endpoint(),
            "https://api.example.invalid/v1beta/models/loopback-model:streamGenerateContent?alt=sse"
        );
        let whole = GeminiProvider::with_key(
            GeminiConfig::new("https://api.example.invalid/v1beta", "m", limits())
                .with_streaming(CapabilityState::Unsupported),
            "not-a-real-key",
        )
        .expect("provider");
        assert_eq!(
            whole.endpoint(),
            "https://api.example.invalid/v1beta/models/m:generateContent",
            "a non-streaming endpoint is a different method, not a different body"
        );
    }

    #[test]
    fn a_leading_system_turn_is_the_system_instruction_and_not_a_turn() {
        let body = body(
            &base(),
            &request(vec![
                ChatMessage::new(Role::System, "one"),
                ChatMessage::new(Role::System, "two"),
                ChatMessage::new(Role::User, "hi"),
            ]),
        );
        assert_eq!(body["systemInstruction"]["parts"][0]["text"], "one\n\ntwo");
        assert_eq!(body["contents"].as_array().expect("contents").len(), 1);
    }

    #[test]
    fn an_empty_turn_is_not_sent_as_an_empty_parts_array() {
        let body = body(
            &base(),
            &request(vec![
                ChatMessage::new(Role::User, "hi"),
                ChatMessage::new(Role::Assistant, ""),
                ChatMessage::new(Role::User, "again"),
            ]),
        );
        let contents = body["contents"].as_array().expect("contents");
        assert_eq!(contents.len(), 1, "the empty model turn is gone");
        assert_eq!(contents[0]["role"], "user");
        assert_eq!(
            contents[0]["parts"].as_array().expect("parts").len(),
            2,
            "and the two user turns are one, so no second user turn sits between a call and \
             its answer"
        );
    }

    #[test]
    fn a_history_that_starts_with_the_model_is_refused_with_a_reason() {
        let error = request_body_for_test(
            &base(),
            &request(vec![ChatMessage::new(Role::Assistant, "I spoke first")]),
        )
        .expect_err("the protocol requires the first turn to be the user's");
        assert!(error.contains("first turn"), "got {error:?}");
    }

    #[test]
    fn a_tool_result_without_a_call_id_is_refused() {
        let error = request_body_for_test(
            &base(),
            &request(vec![
                ChatMessage::new(Role::User, "hi"),
                ChatMessage::new(Role::Tool, "unpaired"),
            ]),
        )
        .expect_err("a result that names no call cannot be placed");
        assert!(error.contains("call id"), "got {error:?}");
    }

    #[test]
    fn a_tool_result_whose_call_is_not_in_the_history_is_refused_by_id() {
        let error = request_body_for_test(
            &base(),
            &request(vec![
                ChatMessage::new(Role::User, "hi"),
                ChatMessage::new(Role::Tool, "orphan").answering("op:missing"),
            ]),
        )
        .expect_err("the name this wire pairs on is unknown");
        assert!(error.contains("op:missing"), "got {error:?}");
    }

    #[test]
    fn the_pairing_name_is_the_wire_spelling_of_the_declared_tool() {
        let body = body(
            &base(),
            &request(vec![
                ChatMessage::new(Role::User, "read it"),
                ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![WireToolCall {
                    id: "op:1".to_string(),
                    name: "fs.read".to_string(),
                    arguments: r#"{"path":"a.txt"}"#.to_string(),
                }]),
                ChatMessage::new(Role::Tool, "contents").answering("op:1"),
            ]),
        );
        let parts = body["contents"]
            .as_array()
            .expect("contents")
            .iter()
            .flat_map(|turn| turn["parts"].as_array().cloned().unwrap_or_default())
            .collect::<Vec<_>>();
        let call = parts
            .iter()
            .find(|part| part.get("functionCall").is_some())
            .expect("the call");
        let result = parts
            .iter()
            .find(|part| part.get("functionResponse").is_some())
            .expect("the result");
        assert_eq!(call["functionCall"]["name"], "fs_read");
        assert_eq!(result["functionResponse"]["name"], "fs_read");
        assert_eq!(result["functionResponse"]["response"]["result"], "contents");
    }

    #[test]
    fn a_request_that_wants_thinking_carries_no_thinking_config() {
        let body = body(&base(), &request(vec![ChatMessage::new(Role::User, "hi")]));
        assert!(body["generationConfig"].get("thinkingConfig").is_none());
    }

    #[test]
    fn the_declaration_states_only_what_this_adapter_actually_does_about_thinking() {
        // The same split the Messages adapter carries (P1-22 ②): `thinkingConfig` is only
        // ever written to *disable* thoughts, so the capability cannot claim the model
        // reasons — only the dialect fact ("budget 0 can be spelled") is reported.
        for (dialect, capability, downgrade) in [
            (
                GeminiThinking::Unspecified,
                CapabilityState::Unknown,
                CapabilityState::Unknown,
            ),
            (
                GeminiThinking::BudgetZeroSpelled,
                CapabilityState::Unknown,
                CapabilityState::Supported,
            ),
            (
                GeminiThinking::Unsupported,
                CapabilityState::Unsupported,
                CapabilityState::Unsupported,
            ),
        ] {
            let provider = GeminiProvider::with_key(
                GeminiConfig::new("https://api.example.invalid/v1beta", "m", limits())
                    .with_thinking(dialect),
                "not-a-real-key",
            )
            .expect("provider");
            assert_eq!(
                provider.model_capabilities().expect("declared").thinking,
                capability,
                "{dialect:?}"
            );
            assert_eq!(
                provider.reasoning_downgrade_support(),
                downgrade,
                "{dialect:?}"
            );
        }
    }

    #[test]
    fn the_debug_output_never_contains_the_key() {
        let provider = GeminiProvider::with_key(
            GeminiConfig::new("https://api.example.invalid/v1beta", "m", limits()),
            "sk-gemini-secret",
        )
        .expect("provider");
        let text = format!("{provider:?}");
        assert!(!text.contains("sk-gemini-secret"));
        assert!(text.contains("<redacted>"));
    }
}
