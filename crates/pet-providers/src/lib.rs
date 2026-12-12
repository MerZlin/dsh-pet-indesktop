//! Provider adapters: a scripted provider for controlled tests and four real streaming
//! protocol clients (Chat Completions, Messages, GenerateContent, Responses).
//!
//! The scripted provider is deterministic on purpose: tests assert *what the
//! harness did* (call counts, cancellation timing, tool ordering), so the model
//! must not be a variable. Each real adapter is an SSE client; its parser is
//! unit-tested offline against recorded wire shapes, and it refuses to run without an API key
//! read from an environment variable — unless the connection declares [`AuthMode::None`], the
//! local-engine mode in which no key is read and no credential header is written (see
//! [`auth`]). The key is never printed, logged or stored in an event.
//!
//! What the adapters share is the *call*: [`sse`] frames the bytes, [`transport`] owns the
//! attempt ledger and the caller's two bounds, [`retry`] turns a failed status and its error
//! body into a class, [`replay`] keeps the vendor-private signatures a response handed back
//! and decides whether the next request may carry them, and [`fault`] names why a response
//! could not be completed. What each owns is what its own protocol means.
//!
//! No adapter invents a model's window: [`limits`] resolves the declared
//! `contextWindow`/`maxOutputTokens` from an explicit CLI override, the product's
//! model config or provider metadata, and refuses a model no source declares.

pub mod anthropic;
pub mod auth;
pub mod capabilities;
pub mod fault;
pub mod fixture;
pub mod gemini;
pub mod limits;
pub mod matching;
pub mod openai;
pub mod replay;
pub mod responses;
pub mod retry;
pub mod script;
pub mod sse;
pub mod transport;

pub use anthropic::{AnthropicConfig, AnthropicProvider, AnthropicThinking};
pub use auth::{auth_mode_of_connection, AuthMode, Credential, NONE_AUTH_PROTOCOLS};
pub use capabilities::{
    resolve as resolve_capabilities, CapabilitySource, DeclaredCapabilities, ResolvedCapabilities,
};
pub use fault::StreamFault;
pub use fixture::{
    FixtureCodec, FixtureError, FixtureProvider, FixtureRecorder, NormalizationKind,
    NormalizationSite, RecordedExchange, RecordedFailure, RecordedRequest, RecordedRequestIn,
    RecordedResponse, RecordedResponseIn, ReplayDecision, ResponseFraming, WireFixture,
    FIXTURE_FORMAT_VERSION,
};
pub use gemini::{GeminiConfig, GeminiProvider, GeminiThinking};
pub use limits::{
    derived_output, resolve, resolve_model_metadata, Declarations, DeclaredLimits, LimitSource,
    ModelListing, ModelMetadata, OutputResolution, ProductModelConfig, ResolvedLimits,
    UndeclaredLimits,
};
pub use matching::{match_model_id, MatchKind, MatchedModelId, UnmatchedModelId};
pub use openai::{
    provider_failure_message, redact_secrets, wire_tool_name, wire_tool_names, OpenAiCompatConfig,
    OpenAiCompatProvider, ReasoningEffort, ReasoningEfforts, SseEvent, StreamAccumulator,
};
pub use replay::{
    CapturedSignature, ReplayPlan, ReplayStore, SignatureShape, WithheldSignature,
    REPLAY_POLICY_NEVER_ACROSS_PROVIDER,
};
pub use responses::{ResponsesConfig, ResponsesProvider, ResponsesThinking};
pub use retry::{
    class_from_error_body, classify_failure, classify_status, classify_status_at,
    parse_retry_after, send_failure_class, status_class, AttemptFailure, RetryDecision,
    RetryPolicy, StatusVerdict,
};
pub use script::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
