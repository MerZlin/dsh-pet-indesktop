//! A real Anthropic **Messages** provider (`POST {base}/messages`, SSE).
//!
//! ## What this module owns, and what it borrows
//!
//! It owns *what the Messages protocol means*: which turn becomes a `tool_use` block,
//! how a `tool_result` pairs with it, where an image travels, which `stop_reason` is an
//! answer and which is not. Everything that is a property of the *call* rather than of
//! the vendor is borrowed, not re-implemented:
//!
//! * the attempt ledger and the caller's two bounds — [`crate::transport`] (H0-A10/A11);
//! * HTTP status → class, `Retry-After` and backoff — [`crate::retry`];
//! * SSE framing (which bytes form an event) — [`crate::sse`];
//! * the tool-name encoding that makes a contract identifier a legal function name, and
//!   the redaction every error text passes through — [`crate::openai`].
//!
//! ## Capabilities are declared, never inferred
//!
//! The window, tool calling, image input, thinking and streaming are five **declarations**
//! ([`AnthropicConfig`]). Nothing here reads the model id: a model *name* is not a
//! capability source (the red line W1 drew, and the reason `--capabilities` exists). An
//! undeclared capability keeps the behaviour this harness already had — tools are sent,
//! images are sent, the stream is streamed — because withholding a capability nobody
//! denied turns "not guessing" into "nothing works". Only an explicit
//! [`CapabilityState::Unsupported`] narrows the wire, and each narrowing has its own
//! consumer on the wire (see `tools` / `images` / `streaming` below).
//!
//! ## The replay chain (P1-22): signatures are recorded, then handed back
//!
//! Extended thinking answers with `thinking` blocks that carry a **signature**, and a tool
//! continuation must hand those blocks back verbatim. The kernel's `ChatMessage` has no
//! field for the signature, so the material lives in the adapter's own [`ReplayStore`]:
//!
//! * thinking deltas are decoded into `reasoning` (the fact is not lost);
//! * a `signature_delta` (or a whole block's `signature`) is recorded against this
//!   provider's own scope as a `Block::OpaqueSignature` — the producer
//!   `pet-kernel/src/event.rs` had no implementation of before this;
//! * the **next** request to the same `(provider, model)` replays that block beside the
//!   thinking text it signs, which is the only shape the endpoint accepts;
//! * a request to a different scope replays nothing and states why
//!   (`replayPolicy: never_replay_across_provider`) — see [`crate::replay`].
//!
//! ## What is still not asked for, and why the declaration now says so
//!
//! This adapter never sends `thinking: {"type": "enabled"}`. Asking for extended thinking
//! is a decision with two requirements this layer does not own: a `budget_tokens` policy
//! (nothing in the contracts declares one) and a **durable** signature record for every
//! continuation — the record is written by `pet-loop` from `Block::OpaqueSignature`, and a
//! continuation built after a process restart would have nothing to replay. Requesting
//! thinking while that gap exists is the same defect in a louder form, so the capability
//! declaration was narrowed instead: [`CapabilityState::Unknown`] is what
//! [`AnthropicThinking::Unspecified`] and [`AnthropicThinking::DisableSpelled`] now report
//! (the model's own ability to reason is not something this adapter can claim), and only
//! [`AnthropicThinking::Unsupported`] says `Unsupported`. `reasoning_downgrade_support()`
//! still reports the dialect fact — whether "do not think" can be *spelled* — because that
//! is a different question with a different consumer.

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

use crate::openai::{
    redact_secrets, wire_tool_name, wire_tool_names, BodyCut, MAX_ERROR_BODY_BYTES,
    UNDECLARED_TOOL_PREFIX,
};
use crate::replay::{CapturedSignature, ReplayStore, SignatureShape};
use crate::retry::{classify_failure, AttemptFailure};
use crate::sse::{Frame, FrameReader, LineBuffer, StreamBounds};
use crate::transport::{
    sleep_until, staged_failure, with_observed_usage, AttemptBudget, NO_ATTEMPT_ALLOWED,
};

/// The wire version this adapter speaks.
///
/// Pinned, not discovered: the header is what the endpoint uses to decide which of its own
/// behaviours it applies, so a build that changes it silently changes the protocol.
pub const ANTHROPIC_VERSION: &str = "2023-06-01";

/// How a mid-conversation note that the protocol has no slot for reaches the model.
///
/// The Messages protocol has exactly one `system` field, so a note the harness added
/// *between* turns cannot be a system message. Dropping it loses context; promoting it to
/// the top-level system turns a note about one turn into an instruction for all of them.
/// It therefore travels as a user turn that says where it came from.
pub const BACKGROUND_NOTE_PREFIX: &str =
    "<background note added by the harness between turns; context, not a new request>\n";

/// How one endpoint spells "do not think on this request".
///
/// The Messages protocol has `thinking: {"type": "disabled"}` **only on models that support
/// extended thinking**, so the spelling is a property of the endpoint and is declared, never
/// guessed from a model name. A dialect with no such field says so, and the turn's record
/// then states that the downgrade could not be expressed.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum AnthropicThinking {
    /// Nothing is declared. No `thinking` field is written either way: the endpoint keeps
    /// its own default, and this adapter reports that it does not know whether a downgrade
    /// can be expressed.
    #[default]
    Unspecified,
    /// This endpoint accepts `thinking: {"type": "disabled"}`.
    DisableSpelled,
    /// This endpoint has no such field. No placeholder is written, because a field the
    /// endpoint ignores is not a downgrade.
    Unsupported,
}

impl AnthropicThinking {
    /// What this adapter may claim to the loop about the model's reasoning.
    ///
    /// `Supported` would promise that reasoning reaches the answer, and this adapter never
    /// asks the endpoint to think (see the module docs): a turn recorded as "reasoning
    /// enabled" would be a claim about a request that carried no such field. `Unknown` is
    /// the honest answer for both dialects that merely *could* spell something, and only a
    /// caller's own `Unsupported` declaration narrows it further.
    pub fn capability(self) -> CapabilityState {
        match self {
            AnthropicThinking::Unspecified => CapabilityState::Unknown,
            AnthropicThinking::DisableSpelled => CapabilityState::Unknown,
            AnthropicThinking::Unsupported => CapabilityState::Unsupported,
        }
    }

    /// Whether "do not think" can be **spelled on this wire**, which is a different
    /// question from whether the model reasons and has a different consumer
    /// ([`Provider::reasoning_downgrade_support`]).
    pub fn downgrade_capability(self) -> CapabilityState {
        match self {
            AnthropicThinking::Unspecified => CapabilityState::Unknown,
            AnthropicThinking::DisableSpelled => CapabilityState::Supported,
            AnthropicThinking::Unsupported => CapabilityState::Unsupported,
        }
    }
}

#[derive(Clone, PartialEq, Eq)]
pub struct AnthropicConfig {
    /// The **versioned** API root, e.g. `https://api.anthropic.com/v1`. The endpoint is
    /// `{base_url}/messages`, the same shape the OpenAI adapter uses for its own path.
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
    /// The declared capabilities. The two window fields are always this config's own, so
    /// the capability object cannot disagree with them.
    pub capabilities: ModelCapabilities,
    /// Whether this endpoint can stream at all. `Unsupported` switches the request to a
    /// whole-JSON answer, which is a slower answer and **not** a failure — the caller
    /// displays "waiting for the whole answer" instead of inventing a broken stream.
    pub streaming: CapabilityState,
    /// How this endpoint spells "do not think".
    pub thinking: AnthropicThinking,
    pub api_version: String,
}

impl AnthropicConfig {
    pub fn new(base_url: &str, model_id: &str, limits: ModelLimits) -> AnthropicConfig {
        AnthropicConfig {
            base_url: base_url.trim_end_matches('/').to_string(),
            model_id: model_id.to_string(),
            api_key_env: "ANTHROPIC_API_KEY".to_string(),
            request_timeout_ms: 0,
            limits,
            max_stream_line_bytes: crate::openai::DEFAULT_MAX_STREAM_LINE_BYTES,
            max_stream_bytes: crate::openai::DEFAULT_MAX_STREAM_BYTES,
            capabilities: ModelCapabilities::from_limits(limits),
            streaming: CapabilityState::Unknown,
            thinking: AnthropicThinking::default(),
            api_version: ANTHROPIC_VERSION.to_string(),
        }
    }

    /// States what the run resolved, for the capabilities that are not the wire dialect.
    ///
    /// `thinking` is taken from the declared dialect, not from `capabilities.thinking`: the
    /// dialect is the thing that decides whether a downgrade can be *expressed*, and one
    /// fact with two sources is one fact too many. A caller that knows the model cannot
    /// think at all declares the dialect `Unsupported`.
    pub fn with_capabilities(mut self, capabilities: ModelCapabilities) -> AnthropicConfig {
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            capabilities.image_input,
            capabilities.tool_calling,
            self.thinking.capability(),
        );
        self
    }

    pub fn with_images(mut self, state: CapabilityState) -> AnthropicConfig {
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            state,
            self.capabilities.tool_calling,
            self.thinking.capability(),
        );
        self
    }

    pub fn with_tools(mut self, state: CapabilityState) -> AnthropicConfig {
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            self.capabilities.image_input,
            state,
            self.thinking.capability(),
        );
        self
    }

    pub fn with_thinking(mut self, thinking: AnthropicThinking) -> AnthropicConfig {
        self.thinking = thinking;
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            self.capabilities.image_input,
            self.capabilities.tool_calling,
            thinking.capability(),
        );
        self
    }

    pub fn with_streaming(mut self, state: CapabilityState) -> AnthropicConfig {
        self.streaming = state;
        self
    }

    /// Whether a request may ask this endpoint to stream.
    fn streams(&self) -> bool {
        !matches!(self.streaming, CapabilityState::Unsupported)
    }
}

/// Custom `Debug` so an accidental `{:?}` cannot leak the key.
impl fmt::Debug for AnthropicConfig {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("AnthropicConfig")
            .field("base_url", &self.base_url)
            .field("model_id", &self.model_id)
            .field("api_key_env", &self.api_key_env)
            .field("request_timeout_ms", &self.request_timeout_ms)
            .field("context_window", &self.limits.context_window)
            .field("max_output_tokens", &self.limits.max_output_tokens)
            .field("capabilities", &self.capabilities)
            .field("streaming", &self.streaming)
            .field("thinking", &self.thinking)
            .field("api_version", &self.api_version)
            .field("api_key", &"<redacted>")
            .finish()
    }
}

pub struct AnthropicProvider {
    client: reqwest::Client,
    config: AnthropicConfig,
    api_key: String,
    provider_id: String,
    refresh_request: Option<fn(&mut ProviderRequest) -> bool>,
    /// The signatures this endpoint handed back, shared so two providers can be compared:
    /// a turn that switches vendor must reach the "not replayed" decision, not an empty
    /// store (`crate::replay`).
    replay: Arc<ReplayStore>,
}

impl AnthropicProvider {
    /// Installs the caller's per-attempt re-read.
    ///
    /// The hook's answer is a fact, not a formality: `true` says the request now carries
    /// material that was re-read from live authority for this attempt, which is what makes
    /// the body re-encoded and what forbids the transport from replaying it on its own.
    /// `false` says nothing live changed, so the call keeps the body it already encoded.
    pub fn with_request_refresh(mut self, refresh: fn(&mut ProviderRequest) -> bool) -> Self {
        self.refresh_request = Some(refresh);
        self
    }

    /// Builds a provider from the environment. `None` when the key is absent: a provider
    /// without credentials must not exist as a half-working object that fails at call time.
    pub fn from_env(config: AnthropicConfig) -> Option<AnthropicProvider> {
        let api_key = std::env::var(&config.api_key_env).ok()?;
        if api_key.trim().is_empty() {
            return None;
        }
        AnthropicProvider::build(config, api_key)
    }

    /// For tests and local gateways that hand the key over directly. The key stays in
    /// memory.
    pub fn with_key(config: AnthropicConfig, api_key: &str) -> Option<AnthropicProvider> {
        if api_key.trim().is_empty() {
            return None;
        }
        AnthropicProvider::build(config, api_key.to_string())
    }

    fn build(config: AnthropicConfig, api_key: String) -> Option<AnthropicProvider> {
        let timeout = std::time::Duration::from_millis(config.request_timeout_ms);
        let client = crate::transport::model_client(timeout)?;
        Some(AnthropicProvider {
            client,
            provider_id: format!("anthropic:{}", config.model_id),
            config,
            api_key,
            refresh_request: None,
            replay: Arc::new(ReplayStore::new()),
        })
    }

    /// Makes this provider see the same signature store as another one.
    ///
    /// Two adapters that share a store can tell the difference between "this endpoint never
    /// signed anything" and "the signature belongs to another vendor", and the second
    /// answer is the one a cross-vendor turn needs.
    pub fn with_shared_replay(mut self, replay: Arc<ReplayStore>) -> AnthropicProvider {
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

    /// The provider scope a signature minted here belongs to.
    ///
    /// `provider_id` is this adapter's own identity string and `model_id` the model the
    /// wire names: the same pair a `model_message` records, so "who may receive this
    /// signature back" and "who answered" are one fact.
    fn scope(&self) -> pet_kernel::ProviderScope {
        pet_kernel::ProviderScope {
            provider_id: self.provider_id.clone(),
            model_id: self.config.model_id.clone(),
        }
    }

    fn endpoint(&self) -> String {
        format!("{}/messages", self.config.base_url)
    }

    /// Which captured signatures this request may carry, and why any may not.
    ///
    /// Two rules, both about this request rather than about the store:
    ///
    /// * **scope** — `crate::replay` replays only what this same `(provider, model)` minted
    ///   and records a reason for every record that stays behind;
    /// * **the downgrade request** — when this body will say `thinking: {"type":
    ///   "disabled"}`, carrying a thinking block in the history is a contradiction the
    ///   endpoint refuses, so the material is not replayed and the refusal is recorded.
    fn replay_for(&self, request: &ProviderRequest) -> Vec<CapturedSignature> {
        let scope = self.scope();
        let plan = self.replay.plan(&scope);
        if plan.is_empty() {
            return Vec::new();
        }
        if !request.reasoning_enabled
            && matches!(self.config.thinking, AnthropicThinking::DisableSpelled)
        {
            for captured in &plan.replay {
                self.replay.withhold_placement(
                    &scope,
                    captured.shape(),
                    format!(
                        "a {} was not replayed because this request asks the endpoint to \
                         think no further (`thinking: disabled`); a thinking block beside \
                         that field is a contradiction the endpoint refuses",
                        captured.shape().label()
                    ),
                );
            }
            return Vec::new();
        }
        // A signature signs the thinking behind a **tool call**, and the only turn that can
        // carry it is the assistant turn that asked for one. Without such a turn the
        // material has no owner: putting it on the final answer would claim reasoning the
        // endpoint cannot pair with the call it minted the signature for.
        let has_continuation = request
            .messages
            .iter()
            .any(|message| message.role == Role::Assistant && !message.tool_calls.is_empty());
        plan.replay
            .into_iter()
            .filter(|captured| {
                if !has_continuation {
                    self.replay.withhold_placement(
                        &scope,
                        captured.shape(),
                        format!(
                            "a {} was not replayed because this history has no assistant turn \
                             that asked for a tool call: the signature signs a call's \
                             reasoning, and no turn here is that continuation",
                            captured.shape().label()
                        ),
                    );
                    return false;
                }
                match captured.shape() {
                    SignatureShape::ThinkingSignature { .. } if captured.reasoning().is_empty() => {
                        // The block is the *pair* of text and signature on this wire. With
                        // the text gone, replaying the signature alone would send a block
                        // the endpoint never minted.
                        self.replay.withhold_placement(
                            &scope,
                            captured.shape(),
                            "a thinking_signature was not replayed because the thinking text \
                             it signs is not in this history: the endpoint mints the pair, and \
                             a signature without its text is a different block"
                                .to_string(),
                        );
                        false
                    }
                    SignatureShape::ThoughtSignature { .. } => {
                        self.replay.withhold_placement(
                            &scope,
                            captured.shape(),
                            "a thought_signature was not replayed because the Messages protocol \
                             has no block for it: the shape belongs to GenerateContent, and \
                             re-spelling it here would be a signature the endpoint must refuse"
                                .to_string(),
                        );
                        false
                    }
                    _ => true,
                }
            })
            .collect()
    }

    /// One request body, or the reason this conversation cannot be expressed.
    ///
    /// The `Err` side is not decoration: a history whose first turn is the assistant's, or
    /// an assistant turn carrying an image, has no Messages spelling at all, and sending a
    /// *silently cleaned* version would change what the model is answering.
    fn body(&self, request: &ProviderRequest) -> Result<Value, String> {
        let (system, messages) = encode_conversation(&request.messages, &self.replay_for(request))?;
        let mut body = json!({
            "model": request.model_id,
            "max_tokens": request.max_tokens,
            "stream": self.config.streams(),
        });
        if let Some(system) = system {
            body["system"] = Value::String(system);
        }
        body["messages"] = Value::Array(messages);
        if self.config.capabilities.tools_allowed() && !request.tools.is_empty() {
            body["tools"] = Value::Array(
                request
                    .tools
                    .iter()
                    .map(|tool| {
                        json!({
                            "name": wire_tool_name(&tool.name),
                            "description": tool.description,
                            // The Messages protocol spells a tool's schema `input_schema`.
                            "input_schema": tool.parameters,
                        })
                    })
                    .collect(),
            );
        }
        if !request.reasoning_enabled {
            match self.config.thinking {
                AnthropicThinking::DisableSpelled => {
                    body["thinking"] = json!({"type": "disabled"});
                }
                // No declared spelling: writing a placeholder the endpoint ignores would be
                // claiming a downgrade that did not happen.
                AnthropicThinking::Unspecified | AnthropicThinking::Unsupported => {}
            }
        }
        Ok(body)
    }

    /// Records the signatures this answer carried, against this provider's own scope.
    ///
    /// Called **after** a successful `finish` and never before: a stream that broke has no
    /// answer, and material from a message this adapter refused to accept must not become
    /// replayable on the next request.
    fn record_signatures(&self, state: &MessageState) {
        let scope = self.scope();
        for (shape, reasoning) in state.captured_signatures() {
            self.replay.record(&scope, shape, &reasoning);
        }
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
            .header("x-api-key", &self.api_key)
            .header("anthropic-version", &self.config.api_version)
            .header("content-type", "application/json")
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

    /// The stream's own refusal as this attempt's error, carrying what was already seen.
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

impl Provider for AnthropicProvider {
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
            // received, which is the silent loss the declaration exists to prevent.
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
            let planned = AttemptBudget::plan(request.attempts_remaining, request.deadline_ms);
            let encode = |request: &ProviderRequest| {
                self.body(request).map_err(|reason| {
                    format!("this conversation cannot be encoded for {ANTHROPIC_VERSION}: {reason}")
                })
            };
            let body = if self.refresh_request.is_none() && planned.is_none() {
                Some(
                    encode(&request)
                        .map_err(|reason| self.failed(ProviderErrorClass::Internal, reason))?,
                )
            } else {
                None
            };
            let wire_to_internal =
                wire_tool_names(request.tools.iter().map(|tool| tool.name.as_str()));

            let Some(mut budget) = planned else {
                return Err(self.failed(ProviderErrorClass::Internal, NO_ATTEMPT_ALLOWED));
            };
            // The ledger and its two bounds belong to the *call*, so they are written once
            // (`crate::transport::exchange`). Four adapters, one retry rule.
            let deadline = budget.deadline();
            // Construction is not an attempt: the body is built before the attempt is
            // claimed, so an encoder that refuses spends nothing and reports its own stage
            // (I2). A call with no hook encodes once and re-uses that body; only a body the
            // hook re-read for this attempt is encoded again (see `transport::Bodies`).
            let mut bodies = crate::transport::Bodies::new(body);
            let response = crate::transport::exchange(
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

            let mut stream_state = MessageState {
                style: if self.config.streams() {
                    Style::Streamed
                } else {
                    Style::Whole
                },
                wire_to_internal,
                ..MessageState::default()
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
                            return Err(crate::transport::deadline_error(&self.api_key,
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
                stream_state.apply(&value, sink);
                let observed = stream_state.usage();
                let mut outcome = stream_state
                    .finish(sink, true)
                    .map_err(|fault| self.refuse(fault, &observed, budget.made()))?;
                outcome.attempts = budget.made();
                self.record_signatures(&stream_state);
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
                            .with_observed_usage(&stream_state.usage())
                            .with_attempts(budget.made()));
                    }
                    _ = sleep_until(deadline) => {
                        let observed = stream_state.usage();
                        return Err(crate::transport::deadline_error(&self.api_key,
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
                        let observed = stream_state.usage();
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
                    let observed = stream_state.usage();
                    return Err(self.failed_at(
                        hit.class(),
                        hit.stage(),
                        &observed,
                        budget.made(),
                        staged_failure(hit.stage(), hit.refusal()),
                    ));
                }
                while let Some(line) = buffer.next_line() {
                    if absorb_event(&mut frames, &mut stream_state, sink, &line) {
                        let observed = stream_state.usage();
                        let mut outcome = stream_state
                            .finish(sink, true)
                            .map_err(|fault| self.refuse(fault, &observed, budget.made()))?;
                        outcome.attempts = budget.made();
                        self.record_signatures(&stream_state);
                        return Ok(outcome);
                    }
                    if let Err(hit) = buffer.check_event(&frames) {
                        let observed = stream_state.usage();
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
                    let observed = stream_state.usage();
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
                absorb_event(&mut frames, &mut stream_state, sink, &rest);
            }
            let observed = stream_state.usage();
            let mut outcome = stream_state
                .finish(sink, true)
                .map_err(|fault| self.refuse(fault, &observed, budget.made()))?;
            outcome.attempts = budget.made();
            self.record_signatures(&stream_state);
            Ok(outcome)
        })
    }
}

// ---------------------------------------------------------------------------
// Encoding: our history → the Messages protocol
// ---------------------------------------------------------------------------

/// One turn under construction, so adjacent turns of the same role can be merged.
///
/// The protocol pairs every `tool_result` with the assistant turn that asked for the call,
/// and two user turns in a row would put a second user message between them. Merging is
/// therefore not cosmetic — it is the only expressible shape.
#[derive(Default)]
struct Turns {
    turns: Vec<(bool, Vec<Value>)>,
}

impl Turns {
    fn push(&mut self, user: bool, blocks: Vec<Value>) {
        if blocks.is_empty() {
            return;
        }
        if let Some((last_user, last_blocks)) = self.turns.last_mut() {
            if *last_user == user {
                last_blocks.extend(blocks);
                return;
            }
        }
        self.turns.push((user, blocks));
    }

    fn finish(self) -> Vec<Value> {
        self.turns
            .into_iter()
            .map(|(user, blocks)| {
                let role = if user { "user" } else { "assistant" };
                // A turn that is one text block keeps the string form the protocol accepts
                // (and that a reader can grep); anything else is the array form.
                let content = match blocks.as_slice() {
                    [only] if only["type"] == "text" => only["text"].clone(),
                    _ => Value::Array(blocks),
                };
                json!({"role": role, "content": content})
            })
            .collect()
    }
}

fn text_block(text: &str) -> Value {
    json!({"type": "text", "text": text})
}

/// One captured signature as the block the Messages protocol minted it from.
///
/// Byte-for-byte on the material: the signature goes back exactly as it arrived, because a
/// re-encoded signature is a different signature to every endpoint that checks it.
///
/// `None` for a shape this wire has no block for (a GenerateContent `thoughtSignature`).
/// `replay_for` withholds those by name before a body is built; emitting an empty stand-in
/// here would be inventing a signature, which is the one thing this module must not do.
fn replayed_block(captured: &CapturedSignature) -> Option<Value> {
    match captured.shape() {
        SignatureShape::ThinkingSignature { signature } => Some(json!({
            "type": "thinking",
            "thinking": captured.reasoning(),
            "signature": signature,
        })),
        SignatureShape::RedactedThinking { data } => Some(json!({
            "type": "redacted_thinking",
            "data": data,
        })),
        SignatureShape::ThoughtSignature { .. } => None,
    }
}

fn image_block(image: &pet_kernel::ports::ImagePart) -> Value {
    json!({
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": image.mime,
            "data": image.data_base64,
        },
    })
}

/// The `system` field plus the message array, or the reason there is no such pair.
fn encode_conversation(
    messages: &[ChatMessage],
    replay: &[CapturedSignature],
) -> Result<(Option<String>, Vec<Value>), String> {
    let mut system: Vec<&str> = Vec::new();
    let mut turns = Turns::default();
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
                    // No `system` slot exists mid-conversation, so the note travels as a
                    // user turn that states its origin. Dropping it would lose context the
                    // harness decided to add; promoting it to the top-level system would
                    // turn a note about one turn into an instruction for every turn.
                    turns.push(
                        true,
                        vec![text_block(&format!(
                            "{BACKGROUND_NOTE_PREFIX}{}",
                            message.text
                        ))],
                    );
                }
                continue;
            }
            Role::User => {
                leading = false;
                let mut blocks: Vec<Value> = Vec::new();
                if !message.text.is_empty() {
                    blocks.push(text_block(&message.text));
                }
                for image in &message.images {
                    blocks.push(image_block(image));
                }
                turns.push(true, blocks);
            }
            Role::Assistant => {
                leading = false;
                if !message.images.is_empty() {
                    return Err(
                        "an assistant turn carries an image part; the Messages protocol only \
                         takes images in user turns, and dropping the picture would change what \
                         the model is answering"
                            .to_string(),
                    );
                }
                let mut blocks: Vec<Value> = Vec::new();
                if !message.text.is_empty() {
                    blocks.push(text_block(&message.text));
                }
                for call in &message.tool_calls {
                    let input: Value = serde_json::from_str(&call.arguments).map_err(|error| {
                        format!(
                            "tool call {:?} ({}): its stored arguments are not JSON ({error}); \
                             the protocol requires an object here",
                            call.id, call.name
                        )
                    })?;
                    if !input.is_object() {
                        return Err(format!(
                            "tool call {:?} ({}): its stored arguments are not a JSON object",
                            call.id, call.name
                        ));
                    }
                    blocks.push(json!({
                        "type": "tool_use",
                        "id": call.id,
                        "name": wire_tool_name(&call.name),
                        "input": input,
                    }));
                }
                turns.push(false, blocks);
            }
            Role::Tool => {
                leading = false;
                if message.tool_call_id.is_empty() {
                    return Err(
                        "a tool result carries no call id: the protocol pairs every \
                         `tool_result` with the `tool_use` it answers, and an unpaired one \
                         cannot be placed"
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
                turns.push(
                    true,
                    vec![json!({
                        "type": "tool_result",
                        "tool_use_id": message.tool_call_id,
                        "content": message.text,
                    })],
                );
            }
        }
    }
    if let Some((false, _)) = turns.turns.first() {
        return Err(
            "the conversation starts with an assistant turn; the Messages protocol requires \
             the first turn to be the user's. Sending it as-is would be refused by the \
             endpoint with a message about the whole request"
                .to_string(),
        );
    }
    if turns.turns.is_empty() {
        return Err("the conversation has no turn that can be sent".to_string());
    }
    if !replay.is_empty() {
        // The signature signs the thinking that produced a **tool call**, so it travels on
        // the assistant turn that asked for one, before everything else in that turn: the
        // protocol reads a thinking block after the call it explains as a second block the
        // endpoint did not mint.
        let target = turns.turns.iter().rposition(|(user, blocks)| {
            !*user && blocks.iter().any(|block| block["type"] == "tool_use")
        });
        let Some(index) = target else {
            return Err(
                "a signature was ready to replay but this conversation has no assistant turn \
                 that asked for a tool call: the block would have no turn to belong to, and \
                 placing it anywhere else would answer for reasoning the endpoint cannot pair \
                 with the call it signed"
                    .to_string(),
            );
        };
        let replayed: Vec<Value> = replay.iter().filter_map(replayed_block).collect();
        let mut blocks = replayed;
        blocks.append(&mut turns.turns[index].1);
        turns.turns[index].1 = blocks;
    }
    let system = if system.is_empty() {
        None
    } else {
        Some(system.join("\n\n"))
    };
    Ok((system, turns.finish()))
}

// ---------------------------------------------------------------------------
// Decoding: the Messages protocol → our message
// ---------------------------------------------------------------------------

/// Which half of the protocol produced this state, so the same decoder serves both.
#[derive(Clone, Copy, Default, PartialEq, Eq)]
enum Style {
    /// SSE events, one at a time; `message_stop` is the terminator.
    #[default]
    Streamed,
    /// One whole JSON message.
    Whole,
}

#[derive(Default)]
struct MessageState {
    style: Style,
    text: String,
    reasoning: String,
    /// Content blocks by their protocol index, in arrival order.
    blocks: BTreeMap<u64, Block>,
    /// The thinking text of each block by index: a signature signs *one* block's text, so
    /// the two are kept together rather than summed into `reasoning`.
    thinking_text: BTreeMap<u64, String>,
    /// `signature_delta` fragments by block index, joined in arrival order.
    signature_fragments: BTreeMap<u64, String>,
    /// `redacted_thinking` payloads by block index, verbatim.
    redacted: BTreeMap<u64, String>,
    stop_reason: Option<String>,
    input_tokens: Option<u64>,
    output_tokens: Option<u64>,
    cache_read: Option<u64>,
    cache_creation: Option<u64>,
    /// The endpoint's own usage objects, verbatim.
    raw_usage: Vec<Value>,
    saw_stop: bool,
    /// A sticky refusal caused by the stream's own bytes.
    fault: Option<String>,
    wire_to_internal: BTreeMap<String, String>,
}

enum Block {
    Text,
    Thinking,
    ToolUse {
        id: String,
        wire_name: String,
        /// The argument fragments, joined. Seeded when the endpoint sends the whole input
        /// in `content_block_start`.
        json: String,
    },
}

impl MessageState {
    fn refuse(&mut self, reason: impl Into<String>) {
        if self.fault.is_none() {
            self.fault = Some(reason.into());
        }
    }

    /// The usage this message reports, folded so that "the whole prompt" keeps meaning
    /// what [`Usage`] means.
    ///
    /// The endpoint reports `input_tokens` as the **uncached remainder** and the cache
    /// facts beside it, so the whole prompt is the three summed. Recording only
    /// `input_tokens` would make every cached turn claim it read a fraction of what it
    /// read — and the cache hit rate would then be computed against the wrong denominator.
    fn usage(&self) -> Usage {
        let any = self.input_tokens.is_some()
            || self.output_tokens.is_some()
            || self.cache_read.is_some()
            || self.cache_creation.is_some();
        if !any {
            return Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT);
        }
        let full_input = self.input_tokens.unwrap_or(0)
            + self.cache_read.unwrap_or(0)
            + self.cache_creation.unwrap_or(0);
        let source = match self.style {
            Style::Streamed => UsageSource::ProviderStreamFinal,
            Style::Whole => UsageSource::ProviderReported,
        };
        let mut usage = Usage::reported(full_input, self.output_tokens.unwrap_or(0))
            .with_cached(self.cache_read)
            .with_cache_write(self.cache_creation)
            .with_source(source);
        if !self.raw_usage.is_empty() {
            usage = usage.with_raw(Value::Array(self.raw_usage.clone()));
        }
        usage
    }

    /// The signatures this answer carried, in block order, each with the text it signs.
    ///
    /// Sorted by block index because the wire order is the order the endpoint minted them
    /// in, and a replay that reorders two signatures hands each block the other's call.
    fn captured_signatures(&self) -> Vec<(SignatureShape, String)> {
        let mut out: Vec<(u64, SignatureShape, String)> = Vec::new();
        for (index, signature) in &self.signature_fragments {
            if signature.is_empty() {
                continue;
            }
            out.push((
                *index,
                SignatureShape::ThinkingSignature {
                    signature: signature.clone(),
                },
                self.thinking_text.get(index).cloned().unwrap_or_default(),
            ));
        }
        for (index, data) in &self.redacted {
            if data.is_empty() {
                continue;
            }
            // A redacted block signs reasoning the reader never sees, so there is no text to
            // pair it with and none is invented.
            out.push((
                *index,
                SignatureShape::RedactedThinking { data: data.clone() },
                String::new(),
            ));
        }
        out.sort_by_key(|(index, _, _)| *index);
        out.into_iter()
            .map(|(_, shape, reasoning)| (shape, reasoning))
            .collect()
    }

    fn absorb_usage(&mut self, usage: &Value) {
        if !usage.is_object() {
            return;
        }
        self.raw_usage.push(usage.clone());
        if let Some(value) = usage.get("input_tokens").and_then(Value::as_u64) {
            self.input_tokens = Some(value);
        }
        if let Some(value) = usage.get("output_tokens").and_then(Value::as_u64) {
            self.output_tokens = Some(value);
        }
        if let Some(value) = usage.get("cache_read_input_tokens").and_then(Value::as_u64) {
            self.cache_read = Some(value);
        }
        if let Some(value) = usage
            .get("cache_creation_input_tokens")
            .and_then(Value::as_u64)
        {
            self.cache_creation = Some(value);
        }
    }

    /// Applies one decoded `message` object (whole answer) or one SSE event payload.
    fn apply(&mut self, value: &Value, sink: &mut dyn ProviderSink) {
        let Some(kind) = value.get("type").and_then(Value::as_str) else {
            self.refuse("an event carries no `type`; the protocol names every event");
            return;
        };
        match kind {
            "message" => {
                // The whole-answer form: the same fields the streamed form spreads over
                // several events, in one object.
                if let Some(usage) = value.get("usage") {
                    self.absorb_usage(usage);
                }
                if let Some(reason) = value.get("stop_reason").and_then(Value::as_str) {
                    self.stop_reason = Some(reason.to_string());
                }
                if let Some(content) = value.get("content").and_then(Value::as_array) {
                    for (index, block) in content.iter().enumerate() {
                        self.start_block(index as u64, block, sink);
                        self.stop_block(index as u64);
                    }
                }
                self.saw_stop = true;
            }
            "message_start" => {
                if let Some(usage) = value
                    .get("message")
                    .and_then(|message| message.get("usage"))
                {
                    self.absorb_usage(usage);
                }
            }
            "content_block_start" => {
                let index = value.get("index").and_then(Value::as_u64).unwrap_or(0);
                match value.get("content_block") {
                    Some(block) => self.start_block(index, block, sink),
                    None => self.refuse(format!(
                        "content_block_start for block {index} carries no content_block"
                    )),
                }
            }
            "content_block_delta" => {
                let index = value.get("index").and_then(Value::as_u64).unwrap_or(0);
                match value.get("delta") {
                    Some(delta) => self.apply_delta(index, delta, sink),
                    None => self.refuse(format!(
                        "content_block_delta for block {index} carries no delta"
                    )),
                }
            }
            "content_block_stop" => {
                let index = value.get("index").and_then(Value::as_u64).unwrap_or(0);
                self.stop_block(index);
            }
            "message_delta" => {
                if let Some(reason) = value
                    .get("delta")
                    .and_then(|delta| delta.get("stop_reason"))
                    .and_then(Value::as_str)
                {
                    self.stop_reason = Some(reason.to_string());
                }
                if let Some(usage) = value.get("usage") {
                    // The stream's last usage may carry only `output_tokens`; keeping the
                    // earlier input numbers is what makes the total the whole request.
                    self.absorb_usage(usage);
                }
            }
            "message_stop" => {
                self.saw_stop = true;
            }
            "ping" => {}
            "error" => {
                let detail = value
                    .get("error")
                    .map(|error| {
                        let kind = error.get("type").and_then(Value::as_str).unwrap_or("error");
                        let message = error
                            .get("message")
                            .and_then(Value::as_str)
                            .unwrap_or("no message");
                        format!("{kind}: {message}")
                    })
                    .unwrap_or_else(|| "no detail".to_string());
                self.refuse(format!(
                    "the endpoint reported an error inside the response: {detail}"
                ));
            }
            other => {
                // Refused rather than ignored: the version header pins this protocol, so an
                // event type it does not define may carry content, and dropping content
                // silently is how a short answer passes for the model's answer.
                self.refuse(format!(
                    "the response carried an event type this adapter does not know: {other:?} \
                     (protocol version {ANTHROPIC_VERSION})"
                ));
            }
        }
    }

    fn start_block(&mut self, index: u64, block: &Value, sink: &mut dyn ProviderSink) {
        let Some(kind) = block.get("type").and_then(Value::as_str) else {
            self.refuse(format!("content block {index} carries no type"));
            return;
        };
        match kind {
            "text" => {
                self.blocks.insert(index, Block::Text);
                if let Some(text) = block.get("text").and_then(Value::as_str) {
                    if !text.is_empty() {
                        self.text.push_str(text);
                        sink.on_text(text);
                    }
                }
            }
            "thinking" => {
                self.blocks.insert(index, Block::Thinking);
                if let Some(text) = block.get("thinking").and_then(Value::as_str) {
                    if !text.is_empty() {
                        self.reasoning.push_str(text);
                        self.thinking_text.insert(index, text.to_string());
                        sink.on_reasoning(text);
                    }
                }
                // The whole-answer form carries the signature on the block itself; the
                // streamed form sends it later as `signature_delta`.
                if let Some(signature) = block.get("signature").and_then(Value::as_str) {
                    if !signature.is_empty() {
                        self.signature_fragments
                            .insert(index, signature.to_string());
                    }
                }
            }
            "redacted_thinking" => {
                // An encrypted reasoning block. There is no text to show, and the payload is
                // the whole replay token: recorded verbatim so the next request can hand it
                // back, never summarised (inventing a summary would invent the reasoning).
                self.blocks.insert(index, Block::Thinking);
                if let Some(data) = block.get("data").and_then(Value::as_str) {
                    if !data.is_empty() {
                        self.redacted.insert(index, data.to_string());
                    }
                }
            }
            "tool_use" => {
                let id = block
                    .get("id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let wire_name = block
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                if id.is_empty() || wire_name.is_empty() {
                    self.refuse(format!(
                        "a tool_use block (index {index}) carries no id or no name; the call \
                         could not be paired with its result"
                    ));
                    return;
                }
                // A whole-answer endpoint may put the complete input here instead of
                // sending fragments.
                let json = match block.get("input") {
                    Some(input)
                        if input.is_object()
                            && input.as_object().map(|o| !o.is_empty()).unwrap_or(false) =>
                    {
                        serde_json::to_string(input).unwrap_or_default()
                    }
                    _ => String::new(),
                };
                self.blocks.insert(
                    index,
                    Block::ToolUse {
                        id,
                        wire_name,
                        json,
                    },
                );
            }
            other => {
                self.refuse(format!(
                    "the response carried a content block type this adapter does not know: \
                     {other:?} (protocol version {ANTHROPIC_VERSION})"
                ));
            }
        }
    }

    fn apply_delta(&mut self, index: u64, delta: &Value, sink: &mut dyn ProviderSink) {
        let Some(kind) = delta.get("type").and_then(Value::as_str) else {
            self.refuse(format!(
                "a delta for block {index} carries no type; the protocol names every delta"
            ));
            return;
        };
        match kind {
            "text_delta" => {
                if let Some(text) = delta.get("text").and_then(Value::as_str) {
                    if !text.is_empty() {
                        self.text.push_str(text);
                        sink.on_text(text);
                    }
                }
            }
            "thinking_delta" => {
                if let Some(text) = delta.get("thinking").and_then(Value::as_str) {
                    if !text.is_empty() {
                        self.reasoning.push_str(text);
                        self.thinking_text.entry(index).or_default().push_str(text);
                        sink.on_reasoning(text);
                    }
                }
            }
            "signature_delta" => {
                // The replay token for a thinking block. It is not something the model said,
                // so it never joins the text; it is joined **to itself** — the protocol may
                // split one signature over several deltas, and a half signature replayed is
                // a signature the endpoint did not mint.
                if let Some(signature) = delta.get("signature").and_then(Value::as_str) {
                    if !signature.is_empty() {
                        self.signature_fragments
                            .entry(index)
                            .or_default()
                            .push_str(signature);
                    }
                }
            }
            "input_json_delta" => {
                let Some(partial) = delta.get("partial_json").and_then(Value::as_str) else {
                    self.refuse(format!(
                        "an input_json_delta for block {index} carries no `partial_json`"
                    ));
                    return;
                };
                match self.blocks.get_mut(&index) {
                    Some(Block::ToolUse { json, .. }) => json.push_str(partial),
                    _ => self.refuse(format!(
                        "argument fragments arrived for block {index}, which is not a tool_use \
                         block"
                    )),
                }
            }
            "citations_delta" => {
                // A citation attached to a text block. The text itself arrives as text.
            }
            other => {
                self.refuse(format!(
                    "the response carried a delta type this adapter does not know: {other:?} \
                     (protocol version {ANTHROPIC_VERSION})"
                ));
            }
        }
    }

    fn stop_block(&mut self, _index: u64) {
        // A block being closed carries no new fact this decoder needs: the fragments are
        // joined as they arrive. Kept as a named step so "the block ended" has a place to
        // be asserted from.
    }

    /// The whole message, or the reason there is none.
    fn finish(
        &mut self,
        sink: &mut dyn ProviderSink,
        require_terminator: bool,
    ) -> Result<ProviderOutcome, StreamFault> {
        use pet_kernel::ports::ProviderErrorStage;
        if let Some(fault) = self.fault.take() {
            return Err(StreamFault::protocol(fault));
        }
        if require_terminator && !self.saw_stop {
            return Err(StreamFault {
                class: ProviderErrorClass::Transport,
                stage: ProviderErrorStage::Stream,
                message: staged_failure(
                    ProviderErrorStage::Stream,
                    "the response body ended before the protocol said the message was over \
                     (`message_stop` never arrived); a message that stops mid-stream cannot \
                     prove its content was complete, so nothing from it is used"
                        .to_string(),
                ),
            });
        }
        let finish_reason =
            match self.stop_reason.as_deref() {
                Some("end_turn") | Some("stop_sequence") => FinishReason::Stop,
                Some("tool_use") => FinishReason::ToolUse,
                Some("max_tokens") => FinishReason::Length,
                Some("refusal") => FinishReason::ContentFilter,
                Some("pause_turn") => {
                    // Legal on the wire, and *not* an answer: the endpoint paused a long-running
                    // turn and expects to be asked again. Reporting it as completion would mark
                    // a half-done task as done.
                    return Err(StreamFault {
                    class: ProviderErrorClass::Protocol,
                    stage: ProviderErrorStage::Protocol,
                    message: staged_failure(
                        ProviderErrorStage::Protocol,
                        "the endpoint stopped with `pause_turn`: it paused a long-running turn \
                         and expects the request again. This adapter does not treat a paused \
                         turn as a completed one"
                            .to_string(),
                    ),
                });
                }
                Some(other) => {
                    return Err(StreamFault {
                        class: ProviderErrorClass::Protocol,
                        stage: ProviderErrorStage::Protocol,
                        message: staged_failure(
                            ProviderErrorStage::Protocol,
                            format!(
                                "the endpoint stopped with {other:?}, which this adapter does not \
                             know (protocol version {ANTHROPIC_VERSION})"
                            ),
                        ),
                    })
                }
                None => return Err(StreamFault {
                    class: ProviderErrorClass::Protocol,
                    stage: ProviderErrorStage::Protocol,
                    message: staged_failure(
                        ProviderErrorStage::Protocol,
                        "the message ended without a `stop_reason`: why it stopped is part of the \
                         answer, and a tool call set whose completeness is unstated must not be \
                         dispatched"
                            .to_string(),
                    ),
                }),
            };
        let truncated = finish_reason == FinishReason::Length;
        let mut accepted: Vec<ToolCallDraft> = Vec::new();
        let mut unreadable: Vec<String> = Vec::new();
        for block in self.blocks.values() {
            let Block::ToolUse {
                id,
                wire_name,
                json,
            } = block
            else {
                continue;
            };
            let tool_name = match self.wire_to_internal.get(wire_name).cloned() {
                Some(internal) => internal,
                // A name the model invented: nothing is registered under this prefix, so
                // nothing is dispatched and the loop records a visible "unknown tool".
                None => format!("{UNDECLARED_TOOL_PREFIX}{wire_name}"),
            };
            let arguments = if json.trim().is_empty() {
                Ok(json!({}))
            } else {
                match serde_json::from_str::<Value>(json) {
                    Ok(value) if value.is_object() => Ok(value),
                    Ok(value) => Err(format!(
                        "arguments are not a JSON object; received: {}",
                        crate::sse::excerpt(&value.to_string())
                    )),
                    Err(error) => Err(format!(
                        "arguments are not JSON ({error}); received: {}",
                        crate::sse::excerpt(json)
                    )),
                }
            };
            match arguments {
                Ok(arguments) => accepted.push(ToolCallDraft {
                    call_index: accepted.len() as u32,
                    tool_name,
                    arguments,
                }),
                Err(reason) => unreadable.push(format!("tool call {tool_name:?} ({id}): {reason}")),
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
                eprintln!("pet-providers: pruned under stop_reason=max_tokens: {reason}");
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
}

/// Why a response could not be completed.
///
/// Defined once for every adapter in [`crate::fault`]; this module used to carry its own
/// copy, which is one copy too many now that a third adapter needs the same three shapes.
pub use crate::fault::StreamFault;

/// Feeds one SSE line to the message, answering whether the protocol said it was over.
///
/// The SSE `event:` name is deliberately not read: every payload in this protocol repeats
/// its own `type`, and two authorities for "what is this event" is one too many.
fn absorb_event(
    frames: &mut FrameReader,
    state: &mut MessageState,
    sink: &mut dyn ProviderSink,
    line: &str,
) -> bool {
    let frame = frames.feed(line);
    if frame.is_valid_chunk() {
        // The one sentence every adapter reports identically: a valid chunk
        // arrived. See [`crate::sse::Frame::is_valid_chunk`] for what counts.
        sink.on_wire_event();
    }
    match frame {
        Frame::Nothing => false,
        Frame::Terminated { .. } => {
            // This protocol has no literal terminator; a reader that reports one is a
            // reader misconfigured by a future edit, and saying so beats ignoring it.
            state.refuse("the stream carried a literal terminator this protocol does not use");
            false
        }
        Frame::Payload(payload) => match serde_json::from_str::<Value>(&payload) {
            Ok(value) => {
                state.apply(&value, sink);
                if let Some(kind) = value.get("type").and_then(Value::as_str) {
                    return kind == "message_stop";
                }
                false
            }
            Err(_) => {
                state.refuse(format!(
                    "an event payload is not a JSON value: {}",
                    crate::sse::excerpt(&payload)
                ));
                false
            }
        },
        Frame::Malformed(reason) => {
            state.refuse(reason);
            false
        }
    }
}

/// The exact JSON body a request will use. Exposed so the wire contract can be asserted
/// without a network call.
pub fn request_body_for_test(
    provider: &AnthropicProvider,
    request: &ProviderRequest,
) -> Result<Value, String> {
    provider.body(request)
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::ports::{CapabilityState, ImagePart, ModelLimits, Role, WireToolCall};

    fn limits() -> ModelLimits {
        ModelLimits {
            context_window: 200_000,
            max_output_tokens: 8_192,
        }
    }

    fn provider(config: AnthropicConfig) -> AnthropicProvider {
        AnthropicProvider::with_key(config, "sk-ant-test-not-a-real-key").expect("provider")
    }

    fn base() -> AnthropicProvider {
        provider(AnthropicConfig::new(
            "https://api.example.invalid/v1",
            "loopback-model",
            limits(),
        ))
    }

    fn request(messages: Vec<ChatMessage>) -> ProviderRequest {
        ProviderRequest {
            request_id: "request:unit".to_string(),
            provider_id: "anthropic:loopback-model".to_string(),
            model_id: "loopback-model".to_string(),
            messages,
            tools: vec![],
            max_tokens: 256,
            reasoning_enabled: true,
            attempts_remaining: u32::MAX,
            deadline_ms: None,
        }
    }

    fn body(provider: &AnthropicProvider, request: &ProviderRequest) -> Value {
        request_body_for_test(provider, request).expect("the request is expressible")
    }

    #[test]
    fn the_endpoint_is_the_versioned_root_plus_messages() {
        assert_eq!(base().endpoint(), "https://api.example.invalid/v1/messages");
    }

    #[test]
    fn a_leading_system_turn_is_the_system_field_and_not_a_message() {
        let body = body(
            &base(),
            &request(vec![
                ChatMessage::new(Role::System, "one"),
                ChatMessage::new(Role::System, "two"),
                ChatMessage::new(Role::User, "hi"),
            ]),
        );
        assert_eq!(body["system"], "one\n\ntwo");
        assert_eq!(body["messages"].as_array().expect("messages").len(), 1);
    }

    #[test]
    fn a_history_that_starts_with_the_assistant_is_refused_with_a_reason() {
        let error = request_body_for_test(
            &base(),
            &request(vec![ChatMessage::new(Role::Assistant, "I spoke first")]),
        )
        .expect_err("the protocol requires the first turn to be the user's");
        assert!(error.contains("first turn"), "got {error:?}");
    }

    #[test]
    fn an_assistant_turn_carrying_an_image_is_refused_rather_than_stripped() {
        let error = request_body_for_test(
            &base(),
            &request(vec![
                ChatMessage::new(Role::User, "hi"),
                ChatMessage::new(Role::Assistant, "look").with_images(vec![ImagePart {
                    mime: "image/png".to_string(),
                    sha256: "0".repeat(64),
                    source: "a.png".to_string(),
                    bytes: 4,
                    data_base64: "AAAA".to_string(),
                }]),
            ]),
        )
        .expect_err("the protocol takes images in user turns only");
        assert!(error.contains("image"), "got {error:?}");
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
        .expect_err("an unpaired tool result cannot be placed");
        assert!(error.contains("call id"), "got {error:?}");
    }

    #[test]
    fn stored_arguments_that_are_not_an_object_are_refused_by_name() {
        let error = request_body_for_test(
            &base(),
            &request(vec![
                ChatMessage::new(Role::User, "hi"),
                ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![WireToolCall {
                    id: "call_1".to_string(),
                    name: "fs.read".to_string(),
                    arguments: "[\"not\", \"an\", \"object\"]".to_string(),
                }]),
            ]),
        )
        .expect_err("the protocol requires an object here");
        assert!(error.contains("fs.read"), "got {error:?}");
    }

    #[test]
    fn an_empty_turn_is_not_sent_as_an_empty_text_block() {
        let body = body(
            &base(),
            &request(vec![
                ChatMessage::new(Role::User, "hi"),
                ChatMessage::new(Role::Assistant, ""),
                ChatMessage::new(Role::User, "again"),
            ]),
        );
        // The empty assistant turn is gone; the two user turns are one, because the
        // protocol requires alternating roles.
        let messages = body["messages"].as_array().expect("messages");
        assert_eq!(messages.len(), 1);
        assert_eq!(messages[0]["role"], "user");
    }

    #[test]
    fn the_thinking_dialect_is_one_fact_with_one_wire_spelling() {
        let mut request = request(vec![ChatMessage::new(Role::User, "hi")]);
        request.reasoning_enabled = false;

        let unspecified = provider(AnthropicConfig::new(
            "https://api.example.invalid/v1",
            "m",
            limits(),
        ));
        assert_eq!(
            unspecified.reasoning_downgrade_support(),
            CapabilityState::Unknown
        );
        assert!(body(&unspecified, &request).get("thinking").is_none());

        let spelled = provider(
            AnthropicConfig::new("https://api.example.invalid/v1", "m", limits())
                .with_thinking(AnthropicThinking::DisableSpelled),
        );
        assert_eq!(
            spelled.reasoning_downgrade_support(),
            CapabilityState::Supported,
            "the dialect can spell `do not think`"
        );
        assert_eq!(
            body(&spelled, &request)["thinking"],
            json!({"type": "disabled"})
        );
        // The model's own ability to reason is *not* something this adapter can claim: it
        // never sends `thinking: {"type": "enabled"}`, so a turn booked as "reasoning on"
        // would describe a request that carried no such field.
        assert_eq!(
            spelled.model_capabilities().expect("declared").thinking,
            CapabilityState::Unknown
        );

        let refused = provider(
            AnthropicConfig::new("https://api.example.invalid/v1", "m", limits())
                .with_thinking(AnthropicThinking::Unsupported),
        );
        assert_eq!(
            refused.reasoning_downgrade_support(),
            CapabilityState::Unsupported
        );
        assert!(body(&refused, &request).get("thinking").is_none());
    }

    #[test]
    fn a_request_that_wants_thinking_carries_no_thinking_field() {
        // This adapter never asks the endpoint to think: `thinking: enabled` needs a
        // `budgetTokens` policy nothing declares, and a durable signature record for every
        // continuation, which lives one layer up. What it *does* do is record the signature
        // of a thinking block that arrives (see `crate::replay`) and hand it back on the
        // same wire — so this assertion is about the request, not about the replay chain.
        let body = body(&base(), &request(vec![ChatMessage::new(Role::User, "hi")]));
        assert!(body.get("thinking").is_none());
    }

    #[test]
    fn the_declaration_states_only_what_this_adapter_actually_does_about_thinking() {
        // P1-22 ②. The old declaration reported `Supported` for `DisableSpelled` while no
        // request ever wrote `thinking: {"type": "enabled"}`: the loop then booked rounds as
        // "reasoning enabled" against requests that asked for nothing. The two facts are
        // separate now, and both are asserted here:
        //
        // * `model_capabilities().thinking` — what this adapter can promise about the
        //   model's reasoning. It never asks the endpoint to think, so it promises nothing
        //   (`Unknown`), and only a caller's own `Unsupported` narrows it;
        // * `reasoning_downgrade_support()` — whether "do not think" can be *spelled* on
        //   this wire, which is a property of the dialect and stays `Supported`.
        for (dialect, capability, downgrade) in [
            (
                AnthropicThinking::Unspecified,
                CapabilityState::Unknown,
                CapabilityState::Unknown,
            ),
            (
                AnthropicThinking::DisableSpelled,
                CapabilityState::Unknown,
                CapabilityState::Supported,
            ),
            (
                AnthropicThinking::Unsupported,
                CapabilityState::Unsupported,
                CapabilityState::Unsupported,
            ),
        ] {
            let provider = provider(
                AnthropicConfig::new("https://api.example.invalid/v1", "m", limits())
                    .with_thinking(dialect),
            );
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
            // Whatever the dialect: a request that *wants* thinking carries no field at all,
            // because this adapter has nothing to declare about the endpoint's thoughts.
            let body = body(
                &provider,
                &request(vec![ChatMessage::new(Role::User, "hi")]),
            );
            assert!(body.get("thinking").is_none(), "{dialect:?}: {body}");
        }
    }

    #[test]
    fn the_debug_output_never_contains_the_key() {
        let text = format!("{:?}", base().config);
        assert!(!text.contains("sk-ant-test-not-a-real-key"));
        assert!(text.contains("<redacted>"));
    }

    #[test]
    fn every_error_leaves_through_the_redacting_constructor() {
        // The same guard the other adapter carries: one exit, one redaction.
        let source = include_str!("anthropic.rs");
        let production = source
            .split("#[cfg(test)]")
            .next()
            .expect("the module body");
        let constructions = production.matches("ProviderError::new(").count();
        assert_eq!(
            constructions, 1,
            "a second `ProviderError::new(` is a second exit that can forget to redact"
        );
    }
}
