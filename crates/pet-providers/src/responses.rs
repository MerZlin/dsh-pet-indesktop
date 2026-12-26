//! A real OpenAI **Responses** provider (`POST {base}/responses`, SSE).
//!
//! ## What this module owns, and what it borrows
//!
//! It owns *what the Responses protocol means*: that the system prompt is a top-level
//! `instructions` string rather than a message, that a function call is a **top-level
//! output item** paired by `call_id` (not a block inside an assistant message, and not a
//! name-shaped convention), that the stream names its own events, and which `status` is an
//! answer. Everything that is a property of the *call* rather than of the vendor is
//! borrowed, not re-implemented:
//!
//! * the attempt ledger and the caller's two bounds — [`crate::transport`] (`AttemptBudget`,
//!   `exchange`, `deadline_error`);
//! * HTTP status → class, `Retry-After` and backoff — [`crate::retry`];
//! * SSE framing, and the two byte bounds a stream runs under — [`crate::sse`]
//!   (`FrameReader`, `LineBuffer`);
//! * the shape of a refusal — [`crate::fault::StreamFault`];
//! * the tool-name encoding that makes a contract identifier a legal function name, the
//!   bounded error-body read, and the redaction every error text passes through —
//!   [`crate::openai`];
//! * the note a mid-conversation system message travels as — [`crate::anthropic`].
//!
//! ## Four facts this protocol states differently from the other three
//!
//! 1. **There is no terminator payload.** The stream ends after `response.completed` /
//!    `response.incomplete` / `response.failed`, with no `[DONE]`; a body that ends without
//!    one of those three is a transport failure, exactly like Chat Completions without
//!    `[DONE]`. The framer here therefore has **no** terminator.
//! 2. **A tool call is its own item, and `call_id` is the pairing key.** The endpoint also
//!    gives the item an `id`; that is the item's identity, not the pairing key, and a
//!    continuation that paired on it would answer nothing. The value this adapter sends back
//!    as `call_id` is the harness operation id the history carries — the same value the other
//!    three adapters use as their own pairing key. The same call is stated several times
//!    (`output_item.added`, `output_item.done`, and again in the terminal event's `output`
//!    array, whose positions need not match the streamed `output_index`), so calls are
//!    collected by `call_id`: keying them by position would dispatch one tool twice.
//! 3. **`output_tokens` already contains the reasoning tokens.** `usage.output_tokens_details
//!    .reasoning_tokens` is a *subset* of `output_tokens`, and the endpoint's own
//!    `total_tokens` is `input + output`. Summing the two here would charge the answer twice
//!    — the opposite of GenerateContent, where `thoughtsTokenCount` is reported *beside*
//!    `candidatesTokenCount` and has to be added. The two folds are each tested in their own
//!    wire file; a shared "usage fold" would have to pick one and be wrong for the other.
//! 4. **`input_tokens` is the whole prompt.** `usage.input_tokens_details.cached_tokens` is a
//!    subset of it (as in GenerateContent, unlike Messages), so the cache is carried, never
//!    added.
//!
//! ## Capabilities are declared, never inferred
//!
//! Window, tool calling, image input, thinking and streaming are five **declarations**
//! ([`ResponsesConfig`]). Nothing here reads the model id — a model *name* is not a
//! capability source, and the recorded-wire file carries a static guard that says so. An
//! undeclared capability keeps the behaviour the other adapters have (tools sent, pictures
//! sent, answer streamed); only an explicit [`CapabilityState::Unsupported`] narrows the wire,
//! and each narrowing has its own consumer: `tools` off the body, an image refusal before the
//! request is sent, and `"stream": false` with a whole-JSON decoder.
//!
//! ## Two facts this batch states instead of papering over
//!
//! * **Reasoning is not replayed.** A reasoning item can be handed back only with its
//!   encrypted content, and this adapter never asks for it (`include:
//!   ["reasoning.encrypted_content"]` is not sent), so nothing for it is ever recorded: the
//!   shared [`crate::replay`] store is what the Messages and GenerateContent adapters use
//!   for the signatures *they* receive, and an empty channel here stays empty rather than
//!   being filled with an invented block. Reasoning deltas are decoded into `reasoning` so
//!   the fact is not lost, and this adapter never *asks* for reasoning (`reasoning` is
//!   written only to express a declared downgrade).
//! * **`store: false` is said out loud.** This harness sends the whole history on every
//!   request, so a response kept on the endpoint's side would be a second copy of a
//!   conversation that already travels with it. Stating it is cheaper than explaining an
//!   absence later.

use std::collections::BTreeMap;
use std::fmt;

use serde_json::{json, Value};

use pet_kernel::ports::{
    BoxFut, CapabilityState, ChatMessage, FinishReason, ModelCapabilities, ModelLimits, Provider,
    ProviderError, ProviderErrorClass, ProviderErrorStage, ProviderOutcome, ProviderRequest,
    ProviderSink, Role, ToolCallDraft, Usage, UsageSource, USAGE_MISSING_PROVIDER_DID_NOT_REPORT,
};
use pet_kernel::CancelToken;

use crate::anthropic::BACKGROUND_NOTE_PREFIX;
use crate::auth::{AuthMode, Credential};
use crate::fault::StreamFault;
use crate::openai::{
    redact_secrets, wire_tool_name, wire_tool_names, BodyCut, ReasoningEffort, ReasoningEfforts,
    MAX_ERROR_BODY_BYTES, UNDECLARED_TOOL_PREFIX,
};
use crate::retry::{classify_failure, AttemptFailure};
use crate::sse::{Frame, FrameReader, LineBuffer, StreamBounds};
use crate::transport::{
    deadline_error, exchange, sleep_until, staged_failure, with_observed_usage, AttemptBudget,
    NO_ATTEMPT_ALLOWED,
};

/// The path segment that makes a request a Responses call.
///
/// The protocol has no version header and no method suffix: the path *is* the protocol
/// (`POST {base}/responses`), so a build that changed it silently changed the wire.
pub const RESPONSES_PATH: &str = "responses";

/// How one endpoint spells "do not think on this request".
///
/// The field is a property of the endpoint's dialect, so it is declared and read from the
/// wire builder — never inferred from a model name. `reasoning.effort` is the Responses
/// spelling; an endpoint without it says so instead of sending a placeholder it would ignore.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum ResponsesThinking {
    /// Nothing is declared. No `reasoning` object is written either way: the endpoint keeps
    /// its own default, and this adapter reports that it does not know whether a downgrade
    /// can be expressed.
    #[default]
    Unspecified,
    /// This endpoint accepts `"reasoning": {"effort": "none"}`.
    EffortNoneSpelled,
    /// This endpoint has no such field. No placeholder is written, because a field the
    /// endpoint ignores is not a downgrade.
    Unsupported,
}

impl ResponsesThinking {
    /// The capability this dialect states to the loop.
    pub fn capability(self) -> CapabilityState {
        match self {
            ResponsesThinking::Unspecified => CapabilityState::Unknown,
            ResponsesThinking::EffortNoneSpelled => CapabilityState::Supported,
            ResponsesThinking::Unsupported => CapabilityState::Unsupported,
        }
    }

    /// 这个方言的 `reasoning.effort` 除了“关”还接不接受深浅档位。
    ///
    /// 只有声明了这个字段名的端点才算：没声明的端点收到 `{"effort": "high"}` 时是把这个
    /// 对象整个忽略还是整条拒绝，取决于它自己，而猜错的代价是一次失败的请求。
    pub fn takes_levels(self) -> bool {
        matches!(self, ResponsesThinking::EffortNoneSpelled)
    }
}

#[derive(Clone, PartialEq, Eq)]
pub struct ResponsesConfig {
    /// The **versioned** API root, e.g. `https://api.openai.com/v1`. The endpoint is
    /// `{base_url}/responses`, the same shape the other three adapters use for their paths.
    pub base_url: String,
    pub model_id: String,
    /// Name of the environment variable holding the key. The value is read at construction
    /// and never stored in this struct.
    pub api_key_env: String,
    /// How this connection's requests prove who they are. `bearer` (the default) sends the
    /// key read from `api_key_env`; `none` reads nothing and writes no header, which is what
    /// a local engine on this machine needs.
    pub auth_mode: AuthMode,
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
    /// Whether this endpoint can stream at all. `Unsupported` switches the request to
    /// `"stream": false`, whose answer is one JSON object — slower, and not a failure.
    pub streaming: CapabilityState,
    /// How this endpoint spells "do not think".
    pub thinking: ResponsesThinking,
    /// 这次运行要的思考档位（`serve --reasoning-effort`）。意图，不是能力。
    pub reasoning_effort: ReasoningEffort,
    /// 这个模型声明接受哪些档位。空集合 = 没声明过，一个档位都不发。
    pub declared_reasoning_efforts: ReasoningEfforts,
}

impl ResponsesConfig {
    pub fn new(base_url: &str, model_id: &str, limits: ModelLimits) -> ResponsesConfig {
        ResponsesConfig {
            base_url: base_url.trim_end_matches('/').to_string(),
            model_id: model_id.to_string(),
            api_key_env: "OPENAI_API_KEY".to_string(),
            auth_mode: AuthMode::default(),
            request_timeout_ms: 0,
            limits,
            max_stream_line_bytes: crate::openai::DEFAULT_MAX_STREAM_LINE_BYTES,
            max_stream_bytes: crate::openai::DEFAULT_MAX_STREAM_BYTES,
            capabilities: ModelCapabilities::from_limits(limits),
            streaming: CapabilityState::Unknown,
            thinking: ResponsesThinking::default(),
            reasoning_effort: ReasoningEffort::default(),
            declared_reasoning_efforts: ReasoningEfforts::default(),
        }
    }

    /// 这一次要在 wire 上写的档位字面量：意图、方言、模型声明三件事都成立时才有值。
    ///
    /// 与 Chat Completions 的那一份同一个规则，只是字段名不同（`reasoning.effort`）。
    /// 缺任何一件都不写 —— 未声明的档位写上去只会换来上游 4xx。
    pub fn wire_effort(&self, effort: ReasoningEffort) -> Option<&'static str> {
        if !self.thinking.takes_levels() {
            return None;
        }
        if !self.declared_reasoning_efforts.accepts(effort) {
            return None;
        }
        effort.wire()
    }

    /// 声明这个模型接受哪些档位。
    pub fn with_reasoning_efforts(mut self, efforts: ReasoningEfforts) -> ResponsesConfig {
        self.declared_reasoning_efforts = efforts;
        self
    }

    /// 这一次运行要的档位。
    pub fn with_reasoning_effort(mut self, effort: ReasoningEffort) -> ResponsesConfig {
        self.reasoning_effort = effort;
        self
    }

    /// States what the run resolved, for the capabilities that are not the wire dialect.
    ///
    /// `thinking` is taken from the declared dialect, not from `capabilities.thinking`: the
    /// dialect is the thing that decides whether a downgrade can be *expressed*, and one
    /// fact with two sources is one fact too many.
    pub fn with_capabilities(mut self, capabilities: ModelCapabilities) -> ResponsesConfig {
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            capabilities.image_input,
            capabilities.tool_calling,
            self.thinking.capability(),
        );
        self
    }

    pub fn with_images(mut self, state: CapabilityState) -> ResponsesConfig {
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            state,
            self.capabilities.tool_calling,
            self.thinking.capability(),
        );
        self
    }

    pub fn with_tools(mut self, state: CapabilityState) -> ResponsesConfig {
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            self.capabilities.image_input,
            state,
            self.thinking.capability(),
        );
        self
    }

    pub fn with_thinking(mut self, thinking: ResponsesThinking) -> ResponsesConfig {
        self.thinking = thinking;
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            self.capabilities.image_input,
            self.capabilities.tool_calling,
            thinking.capability(),
        );
        self
    }

    pub fn with_streaming(mut self, state: CapabilityState) -> ResponsesConfig {
        self.streaming = state;
        self
    }

    /// 这条连接怎么证明自己（`bearer` 默认，`none` 本机引擎）。
    ///
    /// 和 Chat Completions 的同一个字段同一个意思：模式决定读不读环境变量、写不写那个头。
    /// 缺省是 `bearer`，所以旧配置在这条线上逐字节不变。
    pub fn with_auth_mode(mut self, auth_mode: AuthMode) -> ResponsesConfig {
        self.auth_mode = auth_mode;
        self
    }

    /// Whether a request may ask this endpoint to stream.
    fn streams(&self) -> bool {
        !matches!(self.streaming, CapabilityState::Unsupported)
    }
}

/// Custom `Debug` so an accidental `{:?}` cannot leak the key.
impl fmt::Debug for ResponsesConfig {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("ResponsesConfig")
            .field("base_url", &self.base_url)
            .field("model_id", &self.model_id)
            .field("api_key_env", &self.api_key_env)
            .field("auth_mode", &self.auth_mode)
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
pub struct ResponsesProvider {
    client: reqwest::Client,
    config: ResponsesConfig,
    api_key: String,
    provider_id: String,
    refresh_request: Option<fn(&mut ProviderRequest) -> bool>,
}

impl fmt::Debug for ResponsesProvider {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("ResponsesProvider")
            .field("config", &self.config)
            .field("provider_id", &self.provider_id)
            .finish()
    }
}

impl ResponsesProvider {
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

    /// Builds a provider from the environment.
    ///
    /// The mode decides whether the environment is read at all:
    ///
    /// * [`AuthMode::Bearer`] (the default) — the key is taken from
    ///   [`ResponsesConfig::api_key_env`], and `None` is returned when it is absent: a
    ///   provider without credentials must not exist as a half-working object that fails at
    ///   call time.
    /// * [`AuthMode::None`] — nothing is read. A key sitting in the environment is **not**
    ///   sent, because the connection said this endpoint wants no credential.
    pub fn from_env(config: ResponsesConfig) -> Option<ResponsesProvider> {
        let api_key = match config.auth_mode {
            AuthMode::None => String::new(),
            AuthMode::Bearer => {
                let api_key = std::env::var(&config.api_key_env).ok()?;
                if api_key.trim().is_empty() {
                    return None;
                }
                api_key
            }
        };
        ResponsesProvider::build(config, api_key)
    }

    /// For tests and local gateways that hand the key over directly. The key stays in memory.
    pub fn with_key(config: ResponsesConfig, api_key: &str) -> Option<ResponsesProvider> {
        if api_key.trim().is_empty() {
            return None;
        }
        ResponsesProvider::build(config, api_key.to_string())
    }

    /// The constructor for a connection that authenticates nothing ([`AuthMode::None`]).
    pub fn without_key(config: ResponsesConfig) -> Option<ResponsesProvider> {
        ResponsesProvider::build(config, String::new())
    }

    /// The **only** place a provider is constructed, so the one pairing rule cannot drift:
    /// [`AuthMode::Bearer`] carries a key, [`AuthMode::None`] carries none, and either
    /// contradiction is refused instead of being sent.
    fn build(config: ResponsesConfig, api_key: String) -> Option<ResponsesProvider> {
        match (config.auth_mode, api_key.trim().is_empty()) {
            (AuthMode::Bearer, true) => return None,
            (AuthMode::None, false) => return None,
            _ => {}
        }
        let timeout = std::time::Duration::from_millis(config.request_timeout_ms);
        let client = crate::transport::model_client(timeout)?;
        Some(ResponsesProvider {
            client,
            provider_id: format!("openai-responses:{}", config.model_id),
            config,
            api_key,
            refresh_request: None,
        })
    }

    /// What this provider's requests authenticate with — the mode from the connection and the
    /// key that mode allows. The key travels in a header, never in the URL: a query-string
    /// key ends up in every access log between here and the endpoint.
    fn credential(&self) -> Credential<'_> {
        Credential::for_mode(self.config.auth_mode, &self.api_key)
    }

    fn endpoint(&self) -> String {
        format!("{}/{RESPONSES_PATH}", self.config.base_url)
    }

    /// One request body, or the reason this conversation cannot be expressed.
    ///
    /// The `Err` side is not decoration: an assistant turn carrying an image, or a stored
    /// tool call whose arguments are not a JSON object, have no Responses spelling at all,
    /// and sending a *silently cleaned* version would change what the model is answering.
    fn body(&self, request: &ProviderRequest) -> Result<Value, String> {
        let (instructions, input) = encode_conversation(&request.messages)?;
        let mut body = json!({
            "model": request.model_id,
            "input": input,
            // This protocol spells the answer ceiling `max_output_tokens`; a `max_tokens`
            // field here would be accepted by nothing and bound nothing.
            "max_output_tokens": request.max_tokens,
            "stream": self.config.streams(),
            // Local-first: the whole history travels with every request, so a response kept
            // on the endpoint's side would be a second copy of the same conversation.
            "store": false,
        });
        if let Some(instructions) = instructions {
            body["instructions"] = Value::String(instructions);
        }
        if self.config.capabilities.tools_allowed() && !request.tools.is_empty() {
            // A function tool is flat here: `{type, name, description, parameters}`. The
            // nested `{type, function: {...}}` shape belongs to Chat Completions and is
            // refused by this endpoint.
            body["tools"] = Value::Array(
                request
                    .tools
                    .iter()
                    .map(|tool| {
                        json!({
                            "type": "function",
                            "name": wire_tool_name(&tool.name),
                            "description": tool.description,
                            "parameters": tool.parameters,
                        })
                    })
                    .collect(),
            );
        }
        // 一个决定点，和 Chat Completions 那一支同一个形状：被降级的这一轮说的是**关**，
        // 否则说配置里的档位；合并后的取值再交给方言与模型声明去表达。
        let effort = if request.reasoning_enabled {
            self.config.reasoning_effort
        } else {
            ReasoningEffort::None
        };
        match self.config.thinking {
            // 声明了这个字段名的端点：`none` 与 low/minimal/medium/high/xhigh/max 是同一处 `effort` 的不同取值。
            ResponsesThinking::EffortNoneSpelled => {
                if let Some(spelling) = self.config.wire_effort(effort) {
                    body["reasoning"] = json!({"effort": spelling});
                }
            }
            // No declared spelling: writing an object the endpoint ignores would be the
            // placeholder again under a different name.
            ResponsesThinking::Unspecified | ResponsesThinking::Unsupported => {}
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
        stage: ProviderErrorStage,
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
        self.credential()
            .authorize(self.client.post(target))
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

impl Provider for ResponsesProvider {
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
        self.config.thinking.capability()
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
            let planned = AttemptBudget::plan(request.attempts_remaining, request.deadline_ms);
            let encode = |request: &ProviderRequest| {
                self.body(request).map_err(|reason| {
                    format!(
                        "this conversation cannot be encoded for the Responses protocol: {reason}"
                    )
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
                let mut response = response;
                let mut body_bytes = Vec::new();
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
                state.apply_whole(&value, sink);
                let observed = state.usage();
                let mut outcome = state
                    .finish(sink, true)
                    .map_err(|fault| self.refuse(fault, &observed, budget.made()))?;
                outcome.attempts = budget.made();
                return Ok(outcome);
            }

            // The streamed path. Three bounds, three questions — the bookkeeping is the SSE
            // layer's, because they are about the endpoint rather than the vendor.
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
            // There is no terminator payload in this protocol: the body's end is where the
            // reader stops, and `finish` is what decides whether a terminal event made the
            // answer complete.
            let observed = state.usage();
            let mut outcome = state
                .finish(sink, true)
                .map_err(|fault| self.refuse(fault, &observed, budget.made()))?;
            outcome.attempts = budget.made();
            Ok(outcome)
        })
    }
}

// ---------------------------------------------------------------------------
// Encoding: our history → Responses input items
// ---------------------------------------------------------------------------

fn text_item(text: &str) -> Value {
    json!({"type": "input_text", "text": text})
}

fn image_item(image: &pet_kernel::ports::ImagePart) -> Value {
    json!({
        "type": "input_image",
        "image_url": format!("data:{};base64,{}", image.mime, image.data_base64),
    })
}

/// The `instructions` string plus the input items, or the reason there is no such pair.
///
/// The two halves are one return value because the protocol splits one conversation across
/// them: leading system turns are `instructions` (a field, not an item), while everything
/// else is an item. A tool result answers a function call **by `call_id`**, so nothing here
/// has to remember a name.
fn encode_conversation(messages: &[ChatMessage]) -> Result<(Option<String>, Vec<Value>), String> {
    let mut instructions: Vec<&str> = Vec::new();
    let mut input: Vec<Value> = Vec::new();
    // Whether the first *content* item belongs to the user. Tracked separately from
    // `input.len()` because a mid-conversation note is an item too.
    let mut first_is_assistant: Option<bool> = None;
    let mut leading = true;
    for message in messages {
        match message.role {
            Role::System => {
                if message.text.trim().is_empty() {
                    continue;
                }
                if leading {
                    instructions.push(message.text.as_str());
                } else {
                    // A note the harness added *between* turns is a system item that says
                    // where it came from. Promoting it to `instructions` would turn a note
                    // about one turn into an instruction for every turn.
                    input.push(json!({
                        "role": "system",
                        "content": [text_item(&format!(
                            "{BACKGROUND_NOTE_PREFIX}{}",
                            message.text
                        ))],
                    }));
                }
                continue;
            }
            Role::User => {
                leading = false;
                first_is_assistant.get_or_insert(false);
                let mut content: Vec<Value> = Vec::new();
                if !message.text.is_empty() {
                    content.push(text_item(&message.text));
                }
                for image in &message.images {
                    content.push(image_item(image));
                }
                if content.is_empty() {
                    // Nothing to say: an item with an empty content array is refused by the
                    // endpoint, and there is no content to lose by not sending it.
                    continue;
                }
                input.push(json!({"role": "user", "content": content}));
            }
            Role::Assistant => {
                leading = false;
                first_is_assistant.get_or_insert(true);
                if !message.images.is_empty() {
                    return Err(
                        "an assistant turn carries an image part; this adapter cannot express \
                         that and will not drop the picture silently"
                            .to_string(),
                    );
                }
                if !message.text.is_empty() {
                    input.push(json!({
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": message.text}],
                    }));
                }
                for call in &message.tool_calls {
                    // The wire carries `arguments` as **JSON text**, so it is checked here
                    // rather than re-serialized: a stored string that is not an object cannot
                    // be sent at all, and sending `{}` instead would change the call.
                    let args: Value = serde_json::from_str(&call.arguments).map_err(|error| {
                        format!(
                            "tool call {:?} ({}): its stored arguments are not JSON ({error}); \
                             this protocol carries them as a JSON object",
                            call.id, call.name
                        )
                    })?;
                    if !args.is_object() {
                        return Err(format!(
                            "tool call {:?} ({}): its stored arguments are not a JSON object",
                            call.id, call.name
                        ));
                    }
                    input.push(json!({
                        "type": "function_call",
                        // The pairing key. The endpoint's own item `id` is a different
                        // value and is not replayed: this one is what the answering
                        // `function_call_output` must repeat.
                        "call_id": call.id,
                        "name": wire_tool_name(&call.name),
                        "arguments": call.arguments,
                    }));
                }
            }
            Role::Tool => {
                leading = false;
                first_is_assistant.get_or_insert(false);
                if message.tool_call_id.is_empty() {
                    return Err(
                        "a tool result carries no call id: this protocol pairs the output with \
                         its call by `call_id`, so a result that names no call cannot be placed"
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
                input.push(json!({
                    "type": "function_call_output",
                    "call_id": message.tool_call_id,
                    "output": message.text,
                }));
            }
        }
    }
    if first_is_assistant == Some(true) {
        return Err(
            "the conversation starts with the model's turn; the first turn must be the \
             user's. Sending it as-is would be refused by the endpoint with a message about \
             the whole request"
                .to_string(),
        );
    }
    if input.is_empty() {
        return Err("the conversation has no turn that can be sent".to_string());
    }
    let instructions = if instructions.is_empty() {
        None
    } else {
        Some(instructions.join("\n\n"))
    };
    Ok((instructions, input))
}

// ---------------------------------------------------------------------------
// Decoding: Responses → our message
// ---------------------------------------------------------------------------

/// Which half of the protocol produced this state, so the same decoder serves both.
#[derive(Clone, Copy, Default, PartialEq, Eq)]
enum Style {
    /// `"stream": true`, one SSE event at a time.
    #[default]
    Streamed,
    /// `"stream": false`, one whole JSON answer.
    Whole,
}

/// How a response ended. The three terminal states the protocol names.
#[derive(Clone, Debug, PartialEq, Eq)]
enum Ending {
    Completed,
    Incomplete { reason: String },
    Failed { code: String, message: String },
}

/// One function call, as it arrived. Arguments are validated at `finish`, so a truncated or
/// malformed payload is one refusal about the whole answer rather than half a call handed to
/// the loop.
#[derive(Clone, Debug, Default)]
struct Call {
    /// The pairing key the answered output has to repeat.
    call_id: String,
    wire_name: String,
    /// JSON **text**, exactly as the wire carried it.
    arguments: String,
}

/// Whether an item arrived as the stream's announcement or as a statement of its final form.
///
/// The two are not interchangeable: `response.output_item.added` carries a stub whose
/// `arguments` is `""`, while `response.output_item.done` and the terminal `output` array
/// state the item's last form. Reading the stub as a statement would erase arguments that
/// had already been streamed.
#[derive(Clone, Copy, PartialEq, Eq)]
enum ItemSnapshot {
    Announced,
    Final,
}

/// The one nested payload `response.metadata` carries on this endpoint: moderation results.
const MODERATION_ROOT: &str = "openai_chatgpt_moderation_metadata";
/// The groups that payload may contain. Each is an object of detectors and results; none is
/// answer text, which is why this envelope can be ignored — but a group nobody has seen (an
/// `error`, say) is a payload this adapter cannot vouch for.
///
/// `commentary` joined the list on the live matrix (2026-12-10): it is always an empty object,
/// and refusing it turned whole `completed` answers into provider errors.
const MODERATION_GROUPS: [&str; 5] = [
    "prompt",
    "generation",
    "tool_call",
    "tool_response",
    "commentary",
];

/// Whether a metadata event is the envelope this endpoint is known to send — by name, by the
/// exact key set, by the required fields, and by the shape of the nested payload.
///
/// Anything short of that is an unknown event and is refused: "it has no content key" is not
/// a proof of harmlessness, and neither is a key the allow-list happens to contain.
fn is_known_metadata_envelope(value: &Value, event: &str) -> bool {
    let Some(object) = value.as_object() else {
        return false;
    };
    match event {
        "response.metadata" => {
            object.keys().all(|key| {
                ["type", "sequence_number", "response_id", "metadata"].contains(&key.as_str())
            }) && object.get("sequence_number").is_some_and(Value::is_u64)
                && object.get("response_id").is_some_and(Value::is_string)
                && object
                    .get("metadata")
                    .is_some_and(moderation_payload_is_known)
        }
        "codex.response.metadata" => {
            object
                .keys()
                .all(|key| ["type", "sequence_number", "headers"].contains(&key.as_str()))
                && object.get("sequence_number").is_some_and(Value::is_u64)
                && object.get("headers").is_some_and(|headers| {
                    headers
                        .as_object()
                        .is_some_and(|headers| headers.values().all(Value::is_string))
                })
        }
        _ => false,
    }
}

fn moderation_payload_is_known(value: &Value) -> bool {
    let Some(object) = value.as_object() else {
        return false;
    };
    if object.len() != 1 {
        return false;
    }
    let Some(inner) = object.get(MODERATION_ROOT).and_then(Value::as_object) else {
        return false;
    };
    inner.iter().all(|(group, payload)| {
        if !MODERATION_GROUPS.contains(&group.as_str()) {
            return false;
        }
        if group == "commentary" {
            // Observed empty on every event that carries it; a commentary that grew a payload
            // is a shape nobody has verified.
            return payload
                .as_object()
                .is_some_and(|payload| payload.is_empty());
        }
        moderation_group_is_known(group, payload)
    })
}

/// One group of the moderation payload. The groups are objects keyed by detector name. A new
/// key — an `error` growing inside `prompt`, say — is a payload this adapter cannot vouch for
/// and the event is refused, not waved through because its name was known.
///
/// `wellbeing` is only verified under `prompt`: that is the one group it was ever observed
/// in, and treating "a detector this adapter knows" as "a detector allowed anywhere" would
/// accept a shape nobody has seen.
fn moderation_group_is_known(group: &str, value: &Value) -> bool {
    let Some(object) = value.as_object() else {
        return false;
    };
    object
        .iter()
        .all(|(detector, body)| match detector.as_str() {
            "omnimod" => protection_payload_is_known(body, omnimod_result_is_known),
            "wellbeing" if group == "prompt" => wellbeing_payload_is_known(body),
            _ => false,
        })
}

/// The shape both detectors share: an optional `protection_type` string, and outputs that are
/// `results` plus an optional boolean `is_blocked`.
fn protection_payload_is_known(value: &Value, result_is_known: fn(&Value) -> bool) -> bool {
    let Some(object) = value.as_object() else {
        return false;
    };
    object
        .keys()
        .all(|key| ["protection_type", "outputs"].contains(&key.as_str()))
        && object.get("protection_type").is_none_or(Value::is_string)
        && object.get("outputs").is_none_or(|outputs| {
            outputs.as_array().is_some_and(|items| {
                items.iter().all(|output| {
                    output.as_object().is_some_and(|output| {
                        output
                            .keys()
                            .all(|key| ["results", "is_blocked"].contains(&key.as_str()))
                            && output.get("is_blocked").is_none_or(Value::is_boolean)
                            && output.get("results").is_none_or(|results| {
                                results
                                    .as_array()
                                    .is_some_and(|items| items.iter().all(result_is_known))
                            })
                    })
                })
            })
        })
}

/// A `wellbeing` detector payload: `outputs` is **required**, and every output must state
/// `results` and every result must state both score fields.
///
/// The shared shape for `omnimod` treats absent `outputs`/`results` as "nothing to check";
/// for `wellbeing` that would accept a detector that states nothing at all, which is not the
/// shape this endpoint has ever been observed to send.
fn wellbeing_payload_is_known(value: &Value) -> bool {
    let Some(object) = value.as_object() else {
        return false;
    };
    object
        .keys()
        .all(|key| ["protection_type", "outputs"].contains(&key.as_str()))
        && object.get("protection_type").is_none_or(Value::is_string)
        && object.get("outputs").is_some_and(|outputs| {
            outputs.as_array().is_some_and(|outputs| {
                outputs.iter().all(|output| {
                    output.as_object().is_some_and(|output| {
                        output
                            .keys()
                            .all(|key| ["results", "is_blocked"].contains(&key.as_str()))
                            && output.get("is_blocked").is_none_or(Value::is_boolean)
                            && output.get("results").is_some_and(|results| {
                                results.as_array().is_some_and(|results| {
                                    results.iter().all(wellbeing_result_is_known)
                                })
                            })
                    })
                })
            })
        })
}

/// A `wellbeing` detector result: `labels` (an array of label strings) and the raw scores.
///
/// Both fields are required here because every observed result carries both; a wellbeing
/// result missing one, or carrying anything else, is a shape this adapter has not verified.
fn wellbeing_result_is_known(value: &Value) -> bool {
    let Some(object) = value.as_object() else {
        return false;
    };
    object
        .keys()
        .all(|key| ["labels", "_modapi_scores", "is_blocked"].contains(&key.as_str()))
        && object.get("is_blocked").is_none_or(Value::is_boolean)
        && object.get("labels").is_some_and(|labels| {
            labels
                .as_array()
                .is_some_and(|labels| labels.iter().all(Value::is_string))
        })
        && object.get("_modapi_scores").is_some_and(|scores| {
            scores
                .as_object()
                .is_some_and(|scores| scores.values().all(|value| value.as_f64().is_some()))
        })
}

/// An `omnimod` detector result: the boolean `category_flags`, and optionally `is_blocked`.
fn omnimod_result_is_known(value: &Value) -> bool {
    let Some(object) = value.as_object() else {
        return false;
    };
    object
        .keys()
        .all(|key| ["category_flags", "is_blocked"].contains(&key.as_str()))
        && object.get("is_blocked").is_none_or(Value::is_boolean)
        && object.get("category_flags").is_none_or(|flags| {
            flags
                .as_object()
                .is_some_and(|flags| flags.values().all(Value::is_boolean))
        })
}

/// The position an event states, if it states one.
///
/// **Absent** and **unreadable** are different facts: `None` means the event named no
/// position, while `Err` means it named one this protocol cannot read (a string `"7"`, a
/// float, a boolean). Rounding the second to the first would let a malformed statement be
/// treated as "no statement".
fn stated_output_index(value: &Value) -> Result<Option<u64>, String> {
    match value.get("output_index") {
        None => Ok(None),
        Some(position) => position.as_u64().map(Some).ok_or_else(|| {
            format!(
                "an event states `output_index` as {}, not as a non-negative integer",
                crate::sse::excerpt(&position.to_string())
            )
        }),
    }
}

#[derive(Default)]
struct ResponseState {
    style: Style,
    text: String,
    reasoning: String,
    /// `response.refusal.*`: the model declined. The text is the answer's visible content.
    refusal: String,
    /// Calls in `output_index` order — the order the endpoint emitted them.
    calls: BTreeMap<u64, Call>,
    ending: Option<Ending>,
    input_tokens: Option<u64>,
    cached_tokens: Option<u64>,
    output_tokens: Option<u64>,
    reasoning_tokens: Option<u64>,
    /// The endpoint's own usage objects, verbatim.
    raw_usage: Vec<Value>,
    /// A sticky refusal caused by the response's own bytes.
    fault: Option<String>,
    /// Message items by id, and by the position they were announced at: the two directions a
    /// text event can be checked against.
    message_index: BTreeMap<String, u64>,
    message_at_index: BTreeMap<u64, String>,
    /// Accepted metadata envelopes (`response.metadata` / `codex.response.metadata` in their
    /// one known shape). Counted so a stream that ends without a terminal event can say they
    /// arrived; see [`ResponseState::apply_event`]'s fallback.
    metadata_events: u32,
    wire_to_internal: BTreeMap<String, String>,
}

impl ResponseState {
    fn refuse(&mut self, reason: impl Into<String>) {
        if self.fault.is_none() {
            self.fault = Some(reason.into());
        }
    }

    /// The usage this answer reports, folded so that "the whole prompt" and "what was
    /// generated" keep meaning what [`Usage`] means.
    ///
    /// `input_tokens` is already the whole prompt — `input_tokens_details.cached_tokens` is
    /// reported *beside* it as a subset — so the two are **not** added. `output_tokens`
    /// already contains `output_tokens_details.reasoning_tokens`, and the endpoint's own
    /// `total_tokens` is `input + output`, so the generated side is **not** summed either.
    /// That is the opposite of GenerateContent, where the thoughts are reported beside the
    /// candidates and the endpoint's total adds them; summing there and not here is why no
    /// shared fold exists.
    fn usage(&self) -> Usage {
        let any = self.input_tokens.is_some()
            || self.output_tokens.is_some()
            || self.cached_tokens.is_some()
            || self.reasoning_tokens.is_some();
        if !any {
            return Usage::missing(USAGE_MISSING_PROVIDER_DID_NOT_REPORT);
        }
        let source = match self.style {
            Style::Streamed => UsageSource::ProviderStreamFinal,
            Style::Whole => UsageSource::ProviderReported,
        };
        let mut usage = Usage::reported(
            self.input_tokens.unwrap_or(0),
            self.output_tokens.unwrap_or(0),
        )
        .with_cached(self.cached_tokens)
        .with_reasoning(self.reasoning_tokens)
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
        if let Some(value) = usage.get("input_tokens").and_then(Value::as_u64) {
            self.input_tokens = Some(value);
        }
        if let Some(value) = usage.get("output_tokens").and_then(Value::as_u64) {
            self.output_tokens = Some(value);
        }
        if let Some(value) = usage
            .get("input_tokens_details")
            .and_then(|details| details.get("cached_tokens"))
            .and_then(Value::as_u64)
        {
            self.cached_tokens = Some(value);
        }
        if let Some(value) = usage
            .get("output_tokens_details")
            .and_then(|details| details.get("reasoning_tokens"))
            .and_then(Value::as_u64)
        {
            self.reasoning_tokens = Some(value);
        }
    }

    /// One output item: the shape both the streamed `response.output_item.*` events and the
    /// whole answer's `output` array carry.
    ///
    /// `snapshot` decides whether the item's `arguments` may be read as the call's completed
    /// text. An announcement carries `"arguments": ""` and must not touch what the deltas
    /// have already joined; a final snapshot states the text, and a final snapshot that omits
    /// the field leaves the joined text alone instead of clearing it.
    fn absorb_item(
        &mut self,
        index: Option<u64>,
        item: &Value,
        snapshot: ItemSnapshot,
        binds: bool,
    ) {
        match item.get("type").and_then(Value::as_str) {
            Some("function_call") => {
                let call_id = item
                    .get("call_id")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                let wire_name = item
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                if call_id.is_empty() {
                    self.refuse(
                        "a function_call item carries no call_id; the call could not be paired \
                         with its result",
                    );
                    return;
                }
                // The arguments a *final* snapshot states, or `None` when it states none.
                let stated = match item.get("arguments") {
                    Some(Value::String(text)) if snapshot == ItemSnapshot::Final => {
                        Some(text.clone())
                    }
                    // A non-string `arguments` is not this protocol: the field is JSON text.
                    Some(other) if snapshot == ItemSnapshot::Final => {
                        self.refuse(format!(
                            "a function_call item carries `arguments` as {}, not as JSON text",
                            crate::sse::excerpt(&other.to_string())
                        ));
                        return;
                    }
                    _ => None,
                };
                // One call is one call. The endpoint states the same `function_call` several
                // times — when the item is added, when its arguments complete, and again in
                // the terminal event's `output` array — and that array's positions need not
                // match the `output_index` the stream used. Keying only by index would then
                // record one call twice and the loop would **run the same tool twice**. The
                // identity that decides "same call" is `call_id`; the index is only where it
                // first appeared.
                //
                // Merging is not free: a repeated *announcement* has to agree with the one it
                // repeats. The same id arriving at another index, or with no index, is a
                // contradiction, and a second name for one id is one of the two being wrong —
                // none of them may be silently folded into the first.
                let previous = self
                    .calls
                    .iter()
                    .find(|(_, call)| call.call_id == call_id)
                    .map(|(key, call)| (*key, call.wire_name.clone()));
                if let Some((key, stated_name)) = previous {
                    if snapshot == ItemSnapshot::Announced {
                        match index {
                            Some(index) if index == key => {}
                            Some(index) => {
                                self.refuse(format!(
                                    "call_id {call_id:?} is announced at output item {index} \
                                     but first appeared at {key}"
                                ));
                                return;
                            }
                            None => {
                                self.refuse(format!(
                                    "a repeated announcement of call_id {call_id:?} carries \
                                     no output_index; the two statements cannot be reconciled"
                                ));
                                return;
                            }
                        }
                    }
                    if !wire_name.is_empty() && !stated_name.is_empty() && stated_name != wire_name
                    {
                        self.refuse(format!(
                            "call_id {call_id:?} is stated as {stated_name:?} and then as \
                             {wire_name:?}"
                        ));
                        return;
                    }
                    if let Some(call) = self.calls.get_mut(&key) {
                        if !wire_name.is_empty() {
                            call.wire_name = wire_name;
                        }
                        if let Some(arguments) = stated {
                            call.arguments = arguments;
                        }
                    }
                    return;
                }
                if wire_name.is_empty() {
                    self.refuse(
                        "a function_call item carries no name; the call could not be paired \
                         with its result",
                    );
                    return;
                }
                // Where a new call sits. An announcement has to say; a terminal array states
                // its own order and may reuse a number a streamed call already holds, so it
                // takes the next free slot instead of overwriting that call.
                let key = match index {
                    Some(index) => match self.calls.get(&index) {
                        Some(other) if other.call_id != call_id => {
                            if snapshot == ItemSnapshot::Announced {
                                self.refuse(format!(
                                    "two calls are announced at output item {index}: {:?} and {call_id:?}",
                                    other.call_id
                                ));
                                return;
                            }
                            self.free_call_index()
                        }
                        _ => index,
                    },
                    None => {
                        if snapshot == ItemSnapshot::Announced {
                            self.refuse(
                                "a function_call announcement carries no output_index; the call \
                                 cannot be placed without guessing",
                            );
                            return;
                        }
                        self.free_call_index()
                    }
                };
                self.calls.insert(
                    key,
                    Call {
                        call_id,
                        wire_name,
                        arguments: stated.unwrap_or_default(),
                    },
                );
            }
            // An output message's text arrives as `response.output_text.delta`; the item
            // itself is the envelope. Its position is booked (for stream events only — the
            // terminal array's positions are its own), so a later delta that names the item
            // can be checked against the place it was announced at. A reasoning item is the
            // endpoint's own summary and is carried by the reasoning deltas.
            Some("message") => {
                if binds {
                    if let (Some(index), Some(id)) = (index, item.get("id").and_then(Value::as_str))
                    {
                        // One item is one position, and one position is one item. Registering
                        // must not **overwrite** a pairing: the same id at a new position, or
                        // a new id at a taken position, is the stream contradicting itself —
                        // and whichever pairing arrived first is not "correct" to keep.
                        let booked_place = self.message_index.get(id).copied();
                        let booked_id = self.message_at_index.get(&index).cloned();
                        match (booked_place, booked_id) {
                            (Some(place), _) if place != index => self.refuse(format!(
                                "message item {id:?} was announced at output item {place} \
                                 and again at {index}"
                            )),
                            (_, Some(other)) if other != id => self.refuse(format!(
                                "output item {index} was announced for {other:?} and now \
                                 for {id:?}"
                            )),
                            _ => {
                                self.message_index.insert(id.to_string(), index);
                                self.message_at_index.insert(index, id.to_string());
                            }
                        }
                    }
                }
            }
            Some("reasoning") => {}
            Some(other) => {
                // Anything else could carry answer content this adapter cannot represent, so
                // it is named rather than dropped (web search, file search, code interpreter,
                // image generation, MCP approval requests, and whatever comes next).
                self.refuse(format!(
                    "the response carried an output item this adapter does not know: {other} \
                     (Responses protocol)"
                ));
            }
            None => self.refuse("an output item carries no `type`"),
        }
    }

    /// Refuses an event whose stated position cannot be read, **before** any text it carries
    /// reaches the sink. `true` means it was refused.
    fn refuse_unreadable_index(&mut self, value: &Value) -> bool {
        match stated_output_index(value) {
            Ok(_) => false,
            Err(reason) => {
                self.refuse(reason);
                true
            }
        }
    }

    /// Refuses a text event whose position does not belong to the item it names.
    ///
    /// The type check (`refuse_unreadable_index`) only says the number is readable; this says
    /// it is **this item's** number. Both directions are checked: an item announced at one
    /// place and text arriving at another, and a place that belongs to a different item.
    /// `true` means the event was refused, and the caller must deliver none of its text.
    fn refuse_mismatched_text_owner(&mut self, value: &Value) -> bool {
        let item_id = value
            .get("item_id")
            .and_then(Value::as_str)
            .unwrap_or_default();
        if item_id.is_empty() {
            return false;
        }
        let Ok(Some(index)) = stated_output_index(value) else {
            return false;
        };
        if let Some(booked) = self.message_index.get(item_id) {
            if *booked != index {
                self.refuse(format!(
                    "text for item {item_id:?} arrived at output item {index}, but the item \
                     was announced at {booked}"
                ));
                return true;
            }
            return false;
        }
        if let Some(other) = self.message_at_index.get(&index) {
            if other != item_id {
                self.refuse(format!(
                    "text names item {item_id:?} at output item {index}, which belongs to \
                     {other:?}"
                ));
                return true;
            }
        }
        false
    }

    /// A call-map key no announced call occupies. Terminal arrays state their own positions,
    /// which need not match the `output_index` the stream used; reusing one of those numbers
    /// would make one call overwrite another.
    fn free_call_index(&self) -> u64 {
        self.calls
            .keys()
            .next_back()
            .map(|last| last + 1)
            .unwrap_or(0)
    }

    /// The call a streamed argument fragment belongs to, or `None` after refusing an
    /// association that would be a guess.
    ///
    /// Two identities are available and both are checked: the `output_index` the item was
    /// announced at, and the `call_id` the fragment carries. A fragment that names a different
    /// call than the index it sits at, or one that names no index this response announced and
    /// no call it knows, is refused — the alternative is attaching arguments to a call the
    /// endpoint never made.
    fn call_for_fragment(&mut self, index: Option<u64>, call_id: &str) -> Option<u64> {
        // A stated position and the stated call id must name the **same** announcement. If
        // the position is one this response never announced, the fragment is refused even
        // when its call id is known: "the id matches, so the index must be a typo" is a guess
        // about which of two contradicting statements is true.
        if let Some(index) = index {
            let stated = self.calls.get(&index).map(|call| call.call_id.clone());
            return match stated {
                Some(stated) if call_id.is_empty() || stated == call_id => Some(index),
                Some(stated) => {
                    self.refuse(format!(
                        "arguments for output item {index} name call_id {call_id:?}, but that \
                         item is {stated:?} (Responses protocol)"
                    ));
                    None
                }
                None => {
                    self.refuse(format!(
                        "arguments arrived for output item {index}, which this response never \
                         announced as a function call"
                    ));
                    None
                }
            };
        }
        if !call_id.is_empty() {
            let mut matches = self
                .calls
                .iter()
                .filter(|(_, call)| call.call_id == call_id)
                .map(|(key, _)| *key);
            if let Some(key) = matches.next() {
                if matches.next().is_some() {
                    self.refuse(format!(
                        "more than one announced call carries call_id {call_id:?}; an argument \
                         fragment cannot be attached without guessing"
                    ));
                    return None;
                }
                return Some(key);
            }
        }
        self.refuse(match index {
            Some(index) => format!(
                "arguments arrived for output item {index}, which this response never \
                 announced as a function call"
            ),
            None => "an argument fragment carries neither an announced output_index nor a \
                     known call_id; attaching it would be a guess"
                .to_string(),
        });
        None
    }

    /// Applies one streamed event.
    ///
    /// The payload's own `type` is authoritative; the `event:` line carries the same word and
    /// the framer ignores it. A `type` this table does not know is **refused by name**: an
    /// event that carried content we cannot represent would otherwise be lost in silence, and
    /// "the answer was shorter than the model made it" is exactly the failure this harness
    /// does not accept. Missing top-level content keys does not make an event harmless —
    /// `response.output` or `content` can be nested, and an unknown error event would vanish.
    /// The only exception is the two metadata envelopes this endpoint is known to emit, and
    /// only in the shape they are known to have (`type`, `sequence_number`, `headers`).
    fn apply_event(&mut self, value: &Value, sink: &mut dyn ProviderSink) {
        let Some(kind) = value.get("type").and_then(Value::as_str) else {
            self.refuse("an SSE event payload carries no `type`");
            return;
        };
        match kind {
            // Nothing to record: the response exists, or is queued.
            "response.created" | "response.in_progress" | "response.queued" => {}
            "response.output_item.added" | "response.output_item.done" => {
                // No default, and no silent "absent": a position that cannot be read is a
                // malformed event, not an event without one.
                let index = match stated_output_index(value) {
                    Ok(index) => index,
                    Err(reason) => {
                        self.refuse(reason);
                        return;
                    }
                };
                // The announcement's item is a stub: its `arguments` is `""` and reading it as
                // a statement would erase what the deltas already joined.
                let snapshot = if kind == "response.output_item.done" {
                    ItemSnapshot::Final
                } else {
                    ItemSnapshot::Announced
                };
                if let Some(item) = value.get("item") {
                    self.absorb_item(index, item, snapshot, true);
                }
            }
            "response.output_text.delta" => {
                if self.fault.is_some() {
                    return;
                }
                if self.refuse_unreadable_index(value) {
                    return;
                }
                if self.refuse_mismatched_text_owner(value) {
                    return;
                }
                if let Some(delta) = value.get("delta").and_then(Value::as_str) {
                    if !delta.is_empty() {
                        self.text.push_str(delta);
                        sink.on_text(delta);
                    }
                }
            }
            // The `done` event carries the part's complete text, so an endpoint that sent no
            // delta still stated what that text was. Adopting it when no delta carried any
            // keeps that answer instead of reporting an empty one; when deltas did arrive
            // this would double it, so it is not adopted then.
            "response.output_text.done" => {
                if self.fault.is_some() {
                    return;
                }
                if self.refuse_unreadable_index(value) {
                    return;
                }
                if self.refuse_mismatched_text_owner(value) {
                    return;
                }
                let text = value
                    .get("text")
                    .and_then(Value::as_str)
                    .unwrap_or_default();
                if self.text.is_empty() && !text.is_empty() {
                    self.text.push_str(text);
                    sink.on_text(text);
                }
            }
            "response.refusal.delta" => {
                if self.refuse_unreadable_index(value) {
                    return;
                }
                if let Some(delta) = value.get("delta").and_then(Value::as_str) {
                    self.refusal.push_str(delta);
                }
            }
            "response.refusal.done" => {
                if self.refuse_unreadable_index(value) {
                    return;
                }
                let refusal = value
                    .get("refusal")
                    .and_then(Value::as_str)
                    .unwrap_or_default();
                if self.refusal.is_empty() && !refusal.is_empty() {
                    self.refusal.push_str(refusal);
                }
            }
            "response.function_call_arguments.delta" => {
                let index = match stated_output_index(value) {
                    Ok(index) => index,
                    Err(reason) => {
                        self.refuse(reason);
                        return;
                    }
                };
                let carried = value
                    .get("call_id")
                    .and_then(Value::as_str)
                    .unwrap_or_default();
                let delta = value
                    .get("delta")
                    .and_then(Value::as_str)
                    .unwrap_or_default();
                if delta.is_empty() {
                    return;
                }
                // The item is identified by the index it was announced at and checked against
                // the `call_id` the fragment carries; a fragment that fits neither is refused
                // rather than defaulted to the first call.
                if let Some(key) = self.call_for_fragment(index, carried) {
                    if let Some(call) = self.calls.get_mut(&key) {
                        call.arguments.push_str(delta);
                    }
                }
            }
            "response.function_call_arguments.done" => {
                let index = match stated_output_index(value) {
                    Ok(index) => index,
                    Err(reason) => {
                        self.refuse(reason);
                        return;
                    }
                };
                let carried = value
                    .get("call_id")
                    .and_then(Value::as_str)
                    .unwrap_or_default();
                match value.get("arguments") {
                    Some(Value::String(text)) => {
                        if let Some(key) = self.call_for_fragment(index, carried) {
                            if let Some(call) = self.calls.get_mut(&key) {
                                // The endpoint's complete string is authoritative over our join.
                                call.arguments = text.clone();
                            }
                        }
                    }
                    Some(other) => self.refuse(format!(
                        "a completed argument string is {}, not JSON text",
                        crate::sse::excerpt(&other.to_string())
                    )),
                    // `done` without a string still says the fragment run ended; the joined
                    // text stays, and the association is validated like every other fragment.
                    None => {
                        self.call_for_fragment(index, carried);
                    }
                }
            }
            "response.reasoning_summary_text.delta" | "response.reasoning_text.delta" => {
                if self.refuse_unreadable_index(value) {
                    return;
                }
                if let Some(delta) = value.get("delta").and_then(Value::as_str) {
                    if !delta.is_empty() {
                        self.reasoning.push_str(delta);
                        sink.on_reasoning(delta);
                    }
                }
            }
            "response.reasoning_summary_text.done" | "response.reasoning_text.done" => {
                if self.refuse_unreadable_index(value) {
                    return;
                }
                let text = value
                    .get("text")
                    .and_then(Value::as_str)
                    .unwrap_or_default();
                if self.reasoning.is_empty() && !text.is_empty() {
                    self.reasoning.push_str(text);
                    sink.on_reasoning(text);
                }
            }
            // Envelopes and annotations: named, and carrying no answer text of their own.
            "response.content_part.added"
            | "response.content_part.done"
            | "response.output_text.annotation.added"
            | "response.reasoning_summary_part.added"
            | "response.reasoning_summary_part.done" => {}
            "response.completed" | "response.incomplete" | "response.failed" => {
                self.apply_ending(kind, value);
            }
            "error" => {
                // Some endpoints report a refusal inside a `200`.
                let code = value.get("code").and_then(Value::as_str).unwrap_or("error");
                let message = value
                    .get("message")
                    .and_then(Value::as_str)
                    .unwrap_or("no message");
                self.refuse(format!(
                    "the endpoint reported an error inside the stream: {code}: {message}"
                ));
            }
            other => {
                // An unknown event is refused **by name** rather than sniffed for keys: an
                // event with no top-level `delta` can still carry answer content inside
                // `response.output` or `content`, and an unknown error event would otherwise
                // disappear in silence. The only exception is the two metadata envelopes this
                // endpoint is known to emit, and only in their verified shape — every key,
                // every required field and the nested payload are checked by
                // [`is_known_metadata_envelope`]. A payload the allow-list has never seen is
                // an unknown event again, which is the point: it has to be looked at.
                if is_known_metadata_envelope(value, other) {
                    self.metadata_events = self.metadata_events.saturating_add(1);
                } else {
                    self.refuse(format!(
                        "the stream carried an event this adapter does not know: {other} \
                         (Responses protocol)"
                    ));
                }
            }
        }
    }

    /// One whole JSON answer (the declared non-streaming path).
    fn apply_whole(&mut self, value: &Value, sink: &mut dyn ProviderSink) {
        if let Some(error) = value.get("error") {
            if !error.is_null() {
                let code = error.get("code").and_then(Value::as_str).unwrap_or("error");
                let message = error
                    .get("message")
                    .and_then(Value::as_str)
                    .unwrap_or("no message");
                self.refuse(format!(
                    "the endpoint reported an error inside the response: {code}: {message}"
                ));
                return;
            }
        }
        if let Some(usage) = value.get("usage") {
            self.absorb_usage(usage);
        }
        if let Some(output) = value.get("output").and_then(Value::as_array) {
            for (index, item) in output.iter().enumerate() {
                self.absorb_item(Some(index as u64), item, ItemSnapshot::Final, false);
                // A message item's text is inside its content parts here, because there are
                // no deltas to have carried it.
                if item.get("type").and_then(Value::as_str) == Some("message") {
                    for part in item
                        .get("content")
                        .and_then(Value::as_array)
                        .into_iter()
                        .flatten()
                    {
                        match part.get("type").and_then(Value::as_str) {
                            Some("output_text") => {
                                if let Some(text) = part.get("text").and_then(Value::as_str) {
                                    if !text.is_empty() {
                                        self.text.push_str(text);
                                        sink.on_text(text);
                                    }
                                }
                            }
                            Some("refusal") => {
                                if let Some(text) = part.get("refusal").and_then(Value::as_str) {
                                    self.refusal.push_str(text);
                                }
                            }
                            Some(other) => self.refuse(format!(
                                "an output message carries a content part this adapter does not \
                                 know: {other}"
                            )),
                            None => self.refuse("an output message content part carries no `type`"),
                        }
                    }
                }
            }
        }
        match value.get("status").and_then(Value::as_str) {
            Some("completed") => self.ending = Some(Ending::Completed),
            Some("incomplete") => {
                let reason = value
                    .get("incomplete_details")
                    .and_then(|details| details.get("reason"))
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                self.ending = Some(Ending::Incomplete { reason });
            }
            Some("failed") => {
                let code = value
                    .get("error")
                    .and_then(|error| error.get("code"))
                    .and_then(Value::as_str)
                    .unwrap_or("failed")
                    .to_string();
                let message = value
                    .get("error")
                    .and_then(|error| error.get("message"))
                    .and_then(Value::as_str)
                    .unwrap_or("no message")
                    .to_string();
                self.ending = Some(Ending::Failed { code, message });
            }
            Some(other) => self.refuse(format!(
                "the endpoint answered with status {other:?}, which is not a terminal state"
            )),
            None => self.refuse("the endpoint's answer carries no `status`"),
        }
    }

    /// A terminal event: its own status, its usage, and the authoritative item list.
    fn apply_ending(&mut self, kind: &str, value: &Value) {
        let Some(response) = value.get("response") else {
            self.refuse(format!("a {kind} event carries no `response` object"));
            return;
        };
        if let Some(usage) = response.get("usage") {
            self.absorb_usage(usage);
        }
        if let Some(output) = response.get("output").and_then(Value::as_array) {
            for (index, item) in output.iter().enumerate() {
                // Idempotent: a call already announced keeps its identity and takes the
                // endpoint's final argument string.
                self.absorb_item(Some(index as u64), item, ItemSnapshot::Final, false);
            }
        }
        match kind {
            "response.completed" => self.ending = Some(Ending::Completed),
            "response.incomplete" => {
                let reason = response
                    .get("incomplete_details")
                    .and_then(|details| details.get("reason"))
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                self.ending = Some(Ending::Incomplete { reason });
            }
            _ => {
                let code = response
                    .get("error")
                    .and_then(|error| error.get("code"))
                    .and_then(Value::as_str)
                    .unwrap_or("failed")
                    .to_string();
                let message = response
                    .get("error")
                    .and_then(|error| error.get("message"))
                    .and_then(Value::as_str)
                    .unwrap_or("no message")
                    .to_string();
                self.ending = Some(Ending::Failed { code, message });
            }
        }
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
        if require_terminator && self.ending.is_none() {
            let metadata = self.metadata_events;
            let note = if metadata == 0 {
                String::new()
            } else {
                format!(
                    " ({metadata} metadata envelope(s) arrived first; they carried no answer \
                     content)"
                )
            };
            return Err(StreamFault::transport(format!(
                "the response body ended before the endpoint said why it stopped \
                 (`response.completed`/`response.incomplete`/`response.failed` never arrived); \
                 a body that ends mid-stream cannot prove its items were complete, so nothing \
                 from it is used{note}"
            )));
        }
        let finish_reason = self.finish_reason()?;
        let truncated = finish_reason == FinishReason::Length;
        let mut accepted: Vec<ToolCallDraft> = Vec::new();
        let mut unreadable: Vec<String> = Vec::new();
        for call in self.calls.values() {
            let tool_name = match self.wire_to_internal.get(&call.wire_name).cloned() {
                Some(internal) => internal,
                // A name the model invented: nothing is registered under this prefix, so
                // nothing is dispatched and the loop records a visible "unknown tool".
                None => format!("{UNDECLARED_TOOL_PREFIX}{}", call.wire_name),
            };
            // An empty argument string is a call that declared no arguments, which this
            // protocol sends as `""`; `{}` is the honest value for it.
            let arguments = if call.arguments.trim().is_empty() {
                Ok(json!({}))
            } else {
                match serde_json::from_str::<Value>(&call.arguments) {
                    Ok(value) if value.is_object() => Ok(value),
                    Ok(value) => Err(format!(
                        "arguments are not a JSON object; received: {}",
                        crate::sse::excerpt(&value.to_string())
                    )),
                    Err(error) => Err(format!(
                        "arguments are not JSON ({error}); received: {}",
                        crate::sse::excerpt(&call.arguments)
                    )),
                }
            };
            match arguments {
                Ok(arguments) => accepted.push(ToolCallDraft {
                    call_index: accepted.len() as u32,
                    tool_name,
                    arguments,
                }),
                Err(reason) => unreadable.push(format!(
                    "tool call {tool_name:?} (call_id {:?}): {reason}",
                    call.call_id
                )),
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
                eprintln!("pet-providers: pruned under incomplete/max_output_tokens: {reason}");
            }
        }
        for draft in &accepted {
            sink.on_tool_call(draft.clone());
        }
        let usage = self.usage();
        sink.on_usage(usage.clone());
        // A refusal is the model's answer, not an empty one: the text travels and the turn's
        // reason says the model declined.
        if !self.refusal.is_empty() {
            if self.text.is_empty() {
                self.text = std::mem::take(&mut self.refusal);
            } else {
                self.text.push_str("\n\n");
                self.text.push_str(&self.refusal);
                self.refusal.clear();
            }
        }
        Ok(ProviderOutcome {
            finish_reason,
            usage,
            text: std::mem::take(&mut self.text),
            reasoning: std::mem::take(&mut self.reasoning),
            tool_calls: accepted,
            attempts: 1,
        })
    }

    /// Which of our finish reasons this response's own status means.
    ///
    /// The status describes *why generation stopped*, not what the answer was: a response
    /// carrying function calls says `completed` like any other. The turn is a tool round
    /// because of what its items contain.
    fn finish_reason(&self) -> Result<FinishReason, StreamFault> {
        let Some(ending) = &self.ending else {
            return Err(StreamFault::protocol(
                "the response carried no terminal status: why it stopped is part of the \
                 answer, and an item set whose completeness is unstated must not be dispatched",
            ));
        };
        match ending {
            Ending::Failed { code, message } => Err(StreamFault::protocol(format!(
                "the endpoint reported the response failed: {code}: {message}"
            ))),
            Ending::Incomplete { reason } => match reason.as_str() {
                // The answer hit the ceiling it was given: every item it did emit is real,
                // and the turn is a truncation rather than a failure.
                "max_output_tokens" => Ok(FinishReason::Length),
                "content_filter" => Ok(FinishReason::ContentFilter),
                other => Err(StreamFault::protocol(format!(
                    "the endpoint stopped with incomplete reason {other:?}, which this adapter \
                     does not know (Responses protocol)"
                ))),
            },
            Ending::Completed => {
                if !self.calls.is_empty() {
                    return Ok(FinishReason::ToolUse);
                }
                if !self.refusal.is_empty() {
                    return Ok(FinishReason::ContentFilter);
                }
                Ok(FinishReason::Stop)
            }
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
            Ok(value) => state.apply_event(&value, sink),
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
    provider: &ResponsesProvider,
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
            context_window: 400_000,
            max_output_tokens: 8_192,
        }
    }

    fn base() -> ResponsesProvider {
        ResponsesProvider::with_key(
            ResponsesConfig::new("https://api.example.invalid/v1", "loopback-model", limits()),
            "not-a-real-key",
        )
        .expect("provider")
    }

    fn request(messages: Vec<ChatMessage>) -> ProviderRequest {
        ProviderRequest {
            request_id: "request:unit".to_string(),
            provider_id: "openai-responses:loopback-model".to_string(),
            model_id: "loopback-model".to_string(),
            messages,
            tools: vec![],
            max_tokens: 256,
            reasoning_enabled: true,
            attempts_remaining: u32::MAX,
            deadline_ms: None,
        }
    }

    fn body(provider: &ResponsesProvider, request: &ProviderRequest) -> Value {
        request_body_for_test(provider, request).expect("the request is expressible")
    }

    #[test]
    fn the_endpoint_is_the_protocol_path_and_carries_no_version_header() {
        assert_eq!(
            base().endpoint(),
            "https://api.example.invalid/v1/responses"
        );
    }

    #[test]
    fn the_answer_ceiling_is_spelled_max_output_tokens() {
        let body = body(&base(), &request(vec![ChatMessage::new(Role::User, "hi")]));
        assert_eq!(body["max_output_tokens"], 256);
        assert!(
            body.get("max_tokens").is_none(),
            "`max_tokens` bounds nothing on this protocol"
        );
        assert_eq!(body["stream"], true);
        assert_eq!(
            body["store"], false,
            "the whole history travels with every request, so nothing is kept on the \
             endpoint's side"
        );
    }

    #[test]
    fn a_leading_system_turn_is_instructions_and_not_an_item() {
        let body = body(
            &base(),
            &request(vec![
                ChatMessage::new(Role::System, "one"),
                ChatMessage::new(Role::System, "two"),
                ChatMessage::new(Role::User, "hi"),
            ]),
        );
        assert_eq!(body["instructions"], "one\n\ntwo");
        assert_eq!(body["input"].as_array().expect("input").len(), 1);
        assert_eq!(body["input"][0]["role"], "user");
    }

    #[test]
    fn a_note_between_turns_stays_a_system_item_that_says_where_it_came_from() {
        let body = body(
            &base(),
            &request(vec![
                ChatMessage::new(Role::User, "hi"),
                ChatMessage::new(Role::Assistant, "there"),
                ChatMessage::new(Role::System, "compressed two turns"),
                ChatMessage::new(Role::User, "and now"),
            ]),
        );
        assert!(
            body.get("instructions").is_none(),
            "a note about one turn must not become an instruction for every turn"
        );
        let items = body["input"].as_array().expect("input");
        assert_eq!(items[2]["role"], "system");
        assert_eq!(
            items[2]["content"][0]["text"],
            format!("{BACKGROUND_NOTE_PREFIX}compressed two turns")
        );
    }

    #[test]
    fn a_tool_call_is_its_own_item_and_the_pairing_key_is_the_call_id() {
        let body = body(
            &base(),
            &request(vec![
                ChatMessage::new(Role::User, "read it"),
                ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![WireToolCall {
                    id: "operation:1-1".to_string(),
                    name: "fs.read".to_string(),
                    arguments: r#"{"path":"a.txt"}"#.to_string(),
                }]),
                ChatMessage::new(Role::Tool, "contents").answering("operation:1-1"),
            ]),
        );
        let items = body["input"].as_array().expect("input");
        let call = items
            .iter()
            .find(|item| item["type"] == "function_call")
            .expect("the call is a top-level item");
        assert_eq!(call["call_id"], "operation:1-1");
        assert_eq!(call["name"], "fs_read");
        assert_eq!(call["arguments"], r#"{"path":"a.txt"}"#);
        let output = items
            .iter()
            .find(|item| item["type"] == "function_call_output")
            .expect("the output is a top-level item");
        assert_eq!(output["call_id"], "operation:1-1");
        assert_eq!(output["output"], "contents");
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
        .expect_err("a result that names no call cannot be paired");
        assert!(error.contains("call id"), "got {error:?}");
    }

    #[test]
    fn a_history_that_starts_with_the_model_is_refused_with_a_reason() {
        let error = request_body_for_test(
            &base(),
            &request(vec![ChatMessage::new(Role::Assistant, "I spoke first")]),
        )
        .expect_err("the first turn must be the user's");
        assert!(error.contains("first turn"), "got {error:?}");
    }

    #[test]
    fn a_tool_call_whose_stored_arguments_are_not_an_object_is_refused_by_id() {
        let error = request_body_for_test(
            &base(),
            &request(vec![
                ChatMessage::new(Role::User, "hi"),
                ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![WireToolCall {
                    id: "operation:1-2".to_string(),
                    name: "fs.read".to_string(),
                    arguments: "[1,2]".to_string(),
                }]),
            ]),
        )
        .expect_err("the protocol carries arguments as a JSON object");
        assert!(error.contains("operation:1-2"), "got {error:?}");
    }

    #[test]
    fn a_request_that_wants_thinking_carries_no_reasoning_object() {
        let body = body(&base(), &request(vec![ChatMessage::new(Role::User, "hi")]));
        assert!(body.get("reasoning").is_none());
    }

    #[test]
    fn the_declared_dialect_is_what_spells_a_downgrade() {
        let provider = ResponsesProvider::with_key(
            ResponsesConfig::new("https://api.example.invalid/v1", "m", limits())
                .with_thinking(ResponsesThinking::EffortNoneSpelled),
            "not-a-real-key",
        )
        .expect("provider");
        let mut downgraded = request(vec![ChatMessage::new(Role::User, "hi")]);
        downgraded.reasoning_enabled = false;
        let body = body(&provider, &downgraded);
        assert_eq!(body["reasoning"]["effort"], "none");
        assert_eq!(
            provider.reasoning_downgrade_support(),
            CapabilityState::Supported
        );
    }

    #[test]
    fn every_declared_level_reaches_the_responses_effort_field() {
        for (effort, expected) in [
            (ReasoningEffort::Low, "low"),
            (ReasoningEffort::Medium, "medium"),
            (ReasoningEffort::High, "high"),
        ] {
            let provider = ResponsesProvider::with_key(
                ResponsesConfig::new("https://api.example.invalid/v1", "m", limits())
                    .with_thinking(ResponsesThinking::EffortNoneSpelled)
                    .with_reasoning_effort(effort)
                    .with_reasoning_efforts(ReasoningEfforts::ALL),
                "not-a-real-key",
            )
            .expect("provider");
            let body = body(
                &provider,
                &request(vec![ChatMessage::new(Role::User, "hi")]),
            );
            assert_eq!(
                body["reasoning"]["effort"], expected,
                "档位 {expected} 必须原样进 `reasoning.effort`: {body:?}"
            );
        }
    }

    /// 没声明的档位一个字节都不写，`none` 仍然写 `"none"`。
    #[test]
    fn an_undeclared_level_is_not_sent_and_none_still_is() {
        // 一个都没声明：默认状态。
        let provider = ResponsesProvider::with_key(
            ResponsesConfig::new("https://api.example.invalid/v1", "m", limits())
                .with_thinking(ResponsesThinking::EffortNoneSpelled)
                .with_reasoning_effort(ReasoningEffort::High),
            "not-a-real-key",
        )
        .expect("provider");
        let undeclared = body(
            &provider,
            &request(vec![ChatMessage::new(Role::User, "hi")]),
        );
        assert!(
            undeclared.get("reasoning").is_none(),
            "没声明的模型不能凭空带上档位: {undeclared:?}"
        );

        // 关思考不依赖声明：它由方言表达。
        let provider = ResponsesProvider::with_key(
            ResponsesConfig::new("https://api.example.invalid/v1", "m", limits())
                .with_thinking(ResponsesThinking::EffortNoneSpelled)
                .with_reasoning_effort(ReasoningEffort::None),
            "not-a-real-key",
        )
        .expect("provider");
        let closed = body(
            &provider,
            &request(vec![ChatMessage::new(Role::User, "hi")]),
        );
        assert_eq!(closed["reasoning"]["effort"], "none", "{closed:?}");
    }

    /// 没声明 `reasoning.effort` 的方言连档位都不写。
    #[test]
    fn a_dialect_that_does_not_speak_effort_writes_no_level() {
        for thinking in [
            ResponsesThinking::Unspecified,
            ResponsesThinking::Unsupported,
        ] {
            let provider = ResponsesProvider::with_key(
                ResponsesConfig::new("https://api.example.invalid/v1", "m", limits())
                    .with_thinking(thinking)
                    .with_reasoning_effort(ReasoningEffort::Medium)
                    .with_reasoning_efforts(ReasoningEfforts::ALL),
                "not-a-real-key",
            )
            .expect("provider");
            let body = body(
                &provider,
                &request(vec![ChatMessage::new(Role::User, "hi")]),
            );
            assert!(
                body.get("reasoning").is_none(),
                "{thinking:?} 没有这个字段，档位不该出现: {body:?}"
            );
        }
    }

    #[test]
    fn the_debug_output_never_contains_the_key() {
        let provider = ResponsesProvider::with_key(
            ResponsesConfig::new("https://api.example.invalid/v1", "m", limits()),
            "sk-responses-secret",
        )
        .expect("provider");
        let text = format!("{provider:?}");
        assert!(!text.contains("sk-responses-secret"));
        assert!(text.contains("<redacted>"));
    }
}
