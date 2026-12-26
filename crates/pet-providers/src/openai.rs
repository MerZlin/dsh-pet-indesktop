//! A real OpenAI-compatible streaming provider (`POST {base}/chat/completions`,
//! `stream: true`, SSE).
//!
//! Credentials: the API key is read from an environment variable at construction
//! time and kept in a redaction-safe field. It is never printed, never written to
//! an event, and never included in an error message. Nothing in this module reads
//! a credential file.
//!
//! The wire parsing (SSE framing and chunk accumulation) is unit-tested offline
//! against recorded chunk shapes; a live call requires a key in the environment
//! and is deliberately not part of the automated test run.

mod content;
mod stream;

pub use content::{ContentKind, ContentNormalizer};
use std::collections::BTreeMap;
use std::fmt;

use futures_util::StreamExt;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use pet_kernel::ports::{
    BoxFut, CapabilityState, ChatMessage, FinishReason, ImagePart, ModelCapabilities, ModelLimits,
    Provider, ProviderError, ProviderErrorClass, ProviderOutcome, ProviderRequest, ProviderSink,
    Role, ToolCallDraft, Usage, UsageSource,
};
use pet_kernel::CancelToken;

use crate::auth::{AuthMode, Credential};
use crate::retry::{classify_failure, AttemptFailure};
use crate::sse::{BoundHit, Frame, FrameReader, LineBuffer, StreamBounds};
use crate::transport::{staged_failure, with_observed_usage, AttemptBudget, NO_ATTEMPT_ALLOWED};

/// One SSE line may not exceed this, in bytes.
///
/// A frame is the smallest unit the reader can refuse: it accumulates until a newline
/// arrives, and an endpoint that never sends one decides how much memory this process
/// uses. 8 MiB leaves room for a single frame carrying a whole file body in a
/// tool-call argument while still being an order of magnitude past any answer a
/// declared output ceiling can produce.
pub const DEFAULT_MAX_STREAM_LINE_BYTES: u64 = 8 * 1024 * 1024;

/// One response may not exceed this, in total bytes.
///
/// The complement of the line bound: a stream of short, well-formed frames that never
/// ends is just as expensive to hold. 64 MiB is roughly a quarter of a million tokens
/// of text, so reaching it means the endpoint is producing bytes rather than the model
/// producing an answer.
pub const DEFAULT_MAX_STREAM_BYTES: u64 = 64 * 1024 * 1024;

/// How one endpoint spells "do not think on this request" (H0-A13).
///
/// The field is a property of the *endpoint's dialect*, so it is declared here and read
/// from the wire builder — never inferred from a model name, which would be a guess
/// dressed as a capability.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum ReasoningDialect {
    /// Chat Completions: `reasoning_effort: "none"`. Upstream writes the same value
    /// (`dim` `dim-agent-aimux/src/request/reasoning.rs`, and its wire tests assert
    /// `{"reasoning_effort": "none"}` for a disabled intent).
    #[default]
    OpenAiEffort,
    /// DeepSeek / Moonshot and the endpoints that copied them: `thinking: {"type":
    /// "disabled"}` — the spelling `dim`'s `ThinkingType::Disabled` serializes to.
    ThinkingType,
    /// No declared spelling. A downgrade then writes nothing, because a placeholder
    /// object the endpoint ignores is not a downgrade, and the provider reports that it
    /// could not express one.
    Unsupported,
}

impl ReasoningDialect {
    /// The dialect an OpenAI-compatible Chat Completions endpoint speaks, read from
    /// its base URL.
    ///
    /// Only the official DeepSeek host is matched, by exact host equality after URL
    /// parsing — never by suffix or substring — so a look-alike host keeps the
    /// endpoint default.
    pub fn for_base_url(base_url: &str) -> ReasoningDialect {
        let host = reqwest::Url::parse(base_url.trim())
            .ok()
            .filter(|url| matches!(url.scheme(), "http" | "https"))
            .and_then(|url| url.host_str().map(str::to_owned));
        match host.as_deref() {
            Some(host) if host.eq_ignore_ascii_case("api.deepseek.com") => {
                ReasoningDialect::ThinkingType
            }
            _ => ReasoningDialect::OpenAiEffort,
        }
    }

    /// Whether this dialect has a field that means "do not think".
    pub fn can_disable(self) -> bool {
        !matches!(self, ReasoningDialect::Unsupported)
    }

    /// Whether this dialect can carry a *level* beside "off".
    ///
    /// Both OpenAI-dialect spellings can. `openai_chat` writes `reasoning_effort` directly
    /// (OpenAI-style endpoints and relays alike). The DeepSeek-style dialect used to be
    /// "on/off only" here, which made the official `api.deepseek.com` endpoint — whose own
    /// `/models` listing declares `effort.supported_levels` and whose classic chat path sends
    /// `reasoning_effort: "high"` — silently drop every level. On that dialect a level is
    /// written as `reasoning_effort` together with `thinking: {"type": "enabled"}`; "off"
    /// keeps its `thinking.type = "disabled"` spelling.
    pub fn takes_levels(self) -> bool {
        matches!(
            self,
            ReasoningDialect::OpenAiEffort | ReasoningDialect::ThinkingType
        )
    }

    /// The capability this dialect declares to the loop.
    pub fn capability(self) -> pet_kernel::ports::CapabilityState {
        match self {
            ReasoningDialect::Unsupported => pet_kernel::ports::CapabilityState::Unsupported,
            _ => pet_kernel::ports::CapabilityState::Supported,
        }
    }
}

/// 一条请求要的思考档位，也就是 wire 上 `reasoning_effort` 的取值。
///
/// 与 [`ReasoningDialect`] 分工明确：方言说“这个端点用哪个字段表达思考”，档位说“这一轮
/// 要思考多深”。`none` 在这里也有一个成员，因为它是**同一个字段**的一个取值；它与
/// `ProviderRequest::reasoning_enabled == false` 时写的是同一个字面量，所以线上“关思考”
/// 只有一种事实，两条入口不会各说一套。
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum ReasoningEffort {
    /// 不表态：不写 `reasoning_effort`，端点用它自己的默认。
    ///
    /// 这是默认值，也是既有部署的行为：没人在命令行上说过档位，请求就必须与这一批之前
    /// 逐字节相同。
    #[default]
    Unspecified,
    /// 关掉思考。wire 上仍是 `"none"` —— 与降级路径同一个字面量。
    None,
    Minimal,
    Low,
    Medium,
    High,
    XHigh,
    Max,
}

impl ReasoningEffort {
    /// wire 上的字面量。`Unspecified` 没有字面量：它什么都不写。
    ///
    /// The vocabulary is the providers' own: OpenAI-style `minimal`/`low`/`medium`/`high`/
    /// `xhigh`, and DeepSeek V4's `low`/`high`/`max`. A level only ever reaches the wire
    /// when the model's own declaration names it; this list is what can be *expressed*.
    pub fn wire(self) -> Option<&'static str> {
        match self {
            ReasoningEffort::Unspecified => None,
            ReasoningEffort::None => Some("none"),
            ReasoningEffort::Minimal => Some("minimal"),
            ReasoningEffort::Low => Some("low"),
            ReasoningEffort::Medium => Some("medium"),
            ReasoningEffort::High => Some("high"),
            ReasoningEffort::XHigh => Some("xhigh"),
            ReasoningEffort::Max => Some("max"),
        }
    }

    /// 从命令行或配置文件里的字面量读回一个档位。
    ///
    /// 严格：只认供应商声明里出现的档位名（`none`/`minimal`/`low`/`medium`/`high`/
    /// `xhigh`/`max`）。拼错时不返回 `Unspecified` —— 那会让一个打错的
    /// `--reasoning-effort=hgih` 静默变成“不表态”，而调用方以为自己调深了思考。
    pub fn parse(text: &str) -> Option<ReasoningEffort> {
        match text.trim().to_ascii_lowercase().as_str() {
            "none" => Some(ReasoningEffort::None),
            "minimal" => Some(ReasoningEffort::Minimal),
            "low" => Some(ReasoningEffort::Low),
            "medium" => Some(ReasoningEffort::Medium),
            "high" => Some(ReasoningEffort::High),
            "xhigh" => Some(ReasoningEffort::XHigh),
            "max" => Some(ReasoningEffort::Max),
            _ => None,
        }
    }

    /// 这一档在声明与意图里是否成立（线的写法由自身上下文决定）。只给诊断用。
    pub fn as_str(self) -> &'static str {
        match self {
            ReasoningEffort::Unspecified => "unspecified",
            ReasoningEffort::None => "none",
            ReasoningEffort::Minimal => "minimal",
            ReasoningEffort::Low => "low",
            ReasoningEffort::Medium => "medium",
            ReasoningEffort::High => "high",
            ReasoningEffort::XHigh => "xhigh",
            ReasoningEffort::Max => "max",
        }
    }
}

/// 这个模型**声明**接受哪些档位。
///
/// 这是独立于 [`ReasoningDialect`] 的一个事实，而且必须是独立的一个：端点“认
/// `reasoning_effort` 这个字段名”不等于“这个模型认 `high` 这个取值”。只认 `none` 的兼容
/// 网关会把 `high` 当 400 拒掉，代价是整条请求失败，不是“少给了点思考”。
///
/// 默认一个都不认 —— 未声明不等于全接受。`none` 不在这个集合里：关思考由方言单独表达，
/// 任何模型都不必先声明它才能被关掉。
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ReasoningEfforts {
    pub minimal: bool,
    pub low: bool,
    pub medium: bool,
    pub high: bool,
    pub xhigh: bool,
    pub max: bool,
}

impl ReasoningEfforts {
    /// 一个都没声明。就是 `Default`，写成常量是为了在调用点读得出意图。
    pub const NONE: ReasoningEfforts = ReasoningEfforts {
        minimal: false,
        low: false,
        medium: false,
        high: false,
        xhigh: false,
        max: false,
    };

    /// 所有可表达的档位全声明。
    pub const ALL: ReasoningEfforts = ReasoningEfforts {
        minimal: true,
        low: true,
        medium: true,
        high: true,
        xhigh: true,
        max: true,
    };

    /// 从一份档位名称列表读声明。
    ///
    /// 严格（面向命令行与产品文档）：不认识的名字是错，因为一份被默默半读懂的声明，
    /// 是操作者以为自己声明了、harness 却没当回事的那种声明。`none` 是一个已知但
    /// 不需要声明的名字，接受并忽略 —— 它由方言表达，写在这里既不多发也不少发一个字段。
    pub fn parse_names<'a, I>(names: I) -> Result<ReasoningEfforts, String>
    where
        I: IntoIterator<Item = &'a str>,
    {
        let mut efforts = ReasoningEfforts::NONE;
        for name in names {
            match name.trim().to_ascii_lowercase().as_str() {
                "" => {}
                "minimal" => efforts.minimal = true,
                "low" => efforts.low = true,
                "medium" => efforts.medium = true,
                "high" => efforts.high = true,
                "xhigh" => efforts.xhigh = true,
                "max" => efforts.max = true,
                "none" => {}
                other => {
                    return Err(format!(
                        "{other:?} is not a reasoning level; use none/minimal/low/medium/high/xhigh/max"
                    ))
                }
            }
        }
        Ok(efforts)
    }

    /// 这个档位是否被声明过。
    ///
    /// `Unspecified` 与 `None` 恒为真：不表态不需要声明，关思考由方言表达。
    pub fn accepts(self, effort: ReasoningEffort) -> bool {
        match effort {
            ReasoningEffort::Unspecified | ReasoningEffort::None => true,
            ReasoningEffort::Minimal => self.minimal,
            ReasoningEffort::Low => self.low,
            ReasoningEffort::Medium => self.medium,
            ReasoningEffort::High => self.high,
            ReasoningEffort::XHigh => self.xhigh,
            ReasoningEffort::Max => self.max,
        }
    }

    /// 一个档位都没声明。
    pub fn is_empty(self) -> bool {
        !self.minimal && !self.low && !self.medium && !self.high && !self.xhigh && !self.max
    }
}

#[derive(Clone, PartialEq, Eq)]
pub struct OpenAiCompatConfig {
    /// e.g. `https://api.openai.com/v1` — any OpenAI-compatible base URL.
    pub base_url: String,
    pub model_id: String,
    /// Name of the environment variable holding the key. The value is read at
    /// construction and never stored in this struct.
    pub api_key_env: String,
    /// Whole-request HTTP timeout in milliseconds. `0` (the default) means no
    /// whole-request timeout: a live stream is bounded by the loop's stream-idle
    /// watchdog and explicit turn wall clock, never by a hidden client total timeout.
    pub request_timeout_ms: u64,
    /// The model's declared window facts. Required: this adapter has no default
    /// one, so a request can never be built from an invented 4 096-token answer
    /// limit or a guessed context window. Resolution lives in
    /// [`crate::limits`] (CLI override → product model config → provider
    /// metadata discovery).
    pub limits: ModelLimits,
    /// The most bytes one SSE **line** may reach before the response is refused.
    ///
    /// The reader accumulates bytes until it finds a newline, so a line is the one
    /// unit it can refuse before buffering: an endpoint that never sends a newline
    /// (a stuck proxy, a broken gateway) would otherwise decide how much memory this
    /// process uses. Generous because one frame may legitimately carry a whole file
    /// body in a tool-call argument; 8 MiB is far above any answer a declared
    /// `maxOutputTokens` can produce.
    pub max_stream_line_bytes: u64,
    /// The most bytes one **response** may cost in total, however it is sliced.
    ///
    /// A stream that keeps talking must stop even when every line is short and
    /// well-formed. 64 MiB is roughly a quarter of a million tokens of text — two
    /// orders of magnitude past a legitimate answer — so reaching it means the
    /// endpoint, not the model, is producing bytes.
    pub max_stream_bytes: u64,
    /// What this model can be asked to do, beside its window (D4.5-A9).
    ///
    /// Built from the same resolved limits, so it cannot disagree with
    /// [`OpenAiCompatConfig::limits`]; every capability starts [`CapabilityState::Unknown`]
    /// and stays unknown unless a declaration source set it.
    pub capabilities: ModelCapabilities,
    /// How this endpoint spells "do not think on this request" (H0-A13).
    ///
    /// A dialect that has no such field is [`ReasoningDialect::Unsupported`]: the
    /// adapter then writes no placeholder and reports the downgrade as unsupported, so a
    /// turn that asked the model to stop thinking cannot record that it did.
    pub reasoning_dialect: ReasoningDialect,
    /// 这次运行要的思考档位（`serve --reasoning-effort <none|low|medium|high>`）。
    ///
    /// 意图，不是能力：写不写到线上由 [`ReasoningEfforts`] 与方言一起决定，见
    /// [`OpenAiCompatConfig::wire_effort`]。默认 [`ReasoningEffort::Unspecified`]，
    /// 也就是这一批之前那条请求一个字节都不变。
    pub reasoning_effort: ReasoningEffort,
    /// 这个模型**声明**接受哪些档位。
    ///
    /// 空集合（默认）意味着没人为这个模型声明过档位，于是任何档位都不发：凭空带一个
    /// 上游不认的 `reasoning_effort` 换回来的是一次 4xx，而请求里没有任何东西能补救它。
    pub declared_reasoning_efforts: ReasoningEfforts,
    /// How a request proves who it is ([`AuthMode`]).
    ///
    /// Default [`AuthMode::Bearer`]: the key from [`OpenAiCompatConfig::api_key_env`] travels
    /// as `Authorization: Bearer …`, which is exactly what every configuration written before
    /// this field existed meant. [`AuthMode::None`] is the local-engine mode: no key is read,
    /// and neither the streaming request nor the `/models` listing carries a credential header.
    ///
    /// Deliberately **not** inferred from the endpoint looking local: `127.0.0.1` is where a
    /// reverse proxy that does check a key also lives, so the mode is a declared fact or it is
    /// the default (see [`crate::auth`]).
    pub auth_mode: AuthMode,
}

impl OpenAiCompatConfig {
    pub fn new(base_url: &str, model_id: &str, limits: ModelLimits) -> OpenAiCompatConfig {
        OpenAiCompatConfig {
            base_url: base_url.trim_end_matches('/').to_string(),
            model_id: model_id.to_string(),
            api_key_env: "OPENAI_API_KEY".to_string(),
            request_timeout_ms: 0,
            limits,
            max_stream_line_bytes: DEFAULT_MAX_STREAM_LINE_BYTES,
            max_stream_bytes: DEFAULT_MAX_STREAM_BYTES,
            capabilities: ModelCapabilities::from_limits(limits),
            reasoning_dialect: ReasoningDialect::for_base_url(base_url),
            reasoning_effort: ReasoningEffort::default(),
            declared_reasoning_efforts: ReasoningEfforts::default(),
            auth_mode: AuthMode::default(),
        }
    }

    /// 这一次要在 wire 上写的档位字面量。
    ///
    /// 三件事缺一不可：**意图**（这一轮要不要档位）、**方言**（这个端点有没有这个字段、
    /// 它认不认档位）、**声明**（这个模型认不认这一个取值）。缺任何一件都不写 ——
    /// 未声明的档位写上去只会换来上游的 4xx，把“想思考深一点”变成“这一轮失败”。
    pub fn wire_effort(&self, effort: ReasoningEffort) -> Option<&'static str> {
        if !self.reasoning_dialect.takes_levels() {
            return None;
        }
        if !self.declared_reasoning_efforts.accepts(effort) {
            return None;
        }
        effort.wire()
    }

    /// 声明这个模型接受哪些档位。
    pub fn with_reasoning_efforts(mut self, efforts: ReasoningEfforts) -> OpenAiCompatConfig {
        self.declared_reasoning_efforts = efforts;
        self
    }

    /// 这一次运行要的档位。
    pub fn with_reasoning_effort(mut self, effort: ReasoningEffort) -> OpenAiCompatConfig {
        self.reasoning_effort = effort;
        self
    }

    /// States how this connection authenticates ([`AuthMode`]).
    ///
    /// The mode decides both the key requirement and the header, so it is stated **before**
    /// the provider is built: `from_env` reads the variable only for [`AuthMode::Bearer`], and
    /// `without_key` is the constructor for the other mode.
    pub fn with_auth_mode(mut self, auth_mode: AuthMode) -> OpenAiCompatConfig {
        self.auth_mode = auth_mode;
        self
    }

    /// States the capabilities the run resolved. The window fields are the config's own
    /// by construction, so this cannot introduce a second window.
    pub fn with_capabilities(mut self, capabilities: ModelCapabilities) -> OpenAiCompatConfig {
        self.capabilities = ModelCapabilities::declared(
            self.limits,
            capabilities.image_input,
            capabilities.tool_calling,
            capabilities.thinking,
        );
        self
    }
}

/// Custom `Debug` so an accidental `{:?}` cannot leak the key.
impl fmt::Debug for OpenAiCompatConfig {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("OpenAiCompatConfig")
            .field("base_url", &self.base_url)
            .field("model_id", &self.model_id)
            .field("api_key_env", &self.api_key_env)
            .field("request_timeout_ms", &self.request_timeout_ms)
            .field("context_window", &self.limits.context_window)
            .field("max_output_tokens", &self.limits.max_output_tokens)
            .field("capabilities", &self.capabilities)
            .field("reasoning_dialect", &self.reasoning_dialect)
            .field("reasoning_effort", &self.reasoning_effort)
            .field(
                "declared_reasoning_efforts",
                &self.declared_reasoning_efforts,
            )
            .field("auth_mode", &self.auth_mode)
            .field("api_key", &"<redacted>")
            .finish()
    }
}

pub struct OpenAiCompatProvider {
    client: reqwest::Client,
    config: OpenAiCompatConfig,
    api_key: String,
    provider_id: String,
    refresh_request: Option<fn(&mut ProviderRequest) -> bool>,
}

/// One image part, in the array-content form Chat Completions carries.
///
/// The bytes are the file's own (base64 of what the workspace holds), and the mime is the
/// one the adapter decided from those bytes, so the endpoint is told the truth about both.
fn image_part(image: &ImagePart) -> Value {
    serde_json::json!({
        "type": "image_url",
        "image_url": {"url": format!("data:{};base64,{}", image.mime, image.data_base64)},
    })
}

/// The wire spelling of a tool name — an injective, reversible encoding.
///
/// Internal names are contract identifiers (`fs.read`, `exec.run`) and the
/// contract is not up for negotiation with a vendor, so the adapter owns the
/// spelling. The mapping has to be **injective**: a suffix-on-collision scheme
/// ("`a.b` → `a_b`, `a_b` → `a_b_2`") collides with a real tool literally named
/// `a_b_2`, and the losing tool then answers a call meant for another one.
///
/// The encoding is: `_` escapes.
///
/// * `_` → `_-`      (the escape character, doubled)
/// * `.` → `_`       (the common case: contract names are dotted)
/// * any other character the endpoint rejects → `_x` + 4 lowercase hex digits
///
/// `decode(wire_tool_name(x)) == x` for every string, which is what makes the
/// mapping injective.
pub fn wire_tool_name(name: &str) -> String {
    let mut mapped = String::with_capacity(name.len() + 4);
    for character in name.chars() {
        if character.is_ascii_alphanumeric() || character == '-' {
            mapped.push(character);
        } else if character == '_' {
            mapped.push_str("_-");
        } else if character == '.' {
            mapped.push('_');
        } else {
            mapped.push_str(&format!("_x{:04x}", character as u32));
        }
    }
    if mapped.is_empty() {
        // A name may not be empty; keep it deterministic and legal.
        "tool".to_string()
    } else {
        mapped
    }
}

/// The prefix an invented tool name carries when it reaches the loop.
///
/// Nothing is registered under it, so the call cannot be dispatched; the loop records a
/// visible "unknown tool" refusal and the model gets a chance to correct itself — instead
/// of the whole turn dying on one hallucinated name.
pub const UNDECLARED_TOOL_PREFIX: &str = "undeclared.";

/// The internal name a wire spelling came from.
///
/// `None` when the spelling is not the image of the encoding — a model that
/// invents a tool name must not be able to reach a tool that was never declared
/// for this request.
pub fn internal_tool_name(wire: &str) -> Option<String> {
    let mut out = String::with_capacity(wire.len());
    let mut characters = wire.chars().peekable();
    while let Some(character) = characters.next() {
        if character != '_' {
            out.push(character);
            continue;
        }
        match characters.peek().copied() {
            Some('-') => {
                characters.next();
                out.push('_');
            }
            Some('x') => {
                characters.next();
                let mut hex = String::with_capacity(4);
                for _ in 0..4 {
                    hex.push(characters.next()?);
                }
                out.push(char::from_u32(u32::from_str_radix(&hex, 16).ok()?)?);
            }
            // `.` (the usual case) or a name that ends inside an escape.
            _ => out.push('.'),
        }
    }
    Some(out)
}

/// Wire name → internal name for one request.
///
/// The encoding is injective, so there is no collision to paper over: two
/// distinct internal names always keep two distinct wire names.
pub fn wire_tool_names<'a>(names: impl Iterator<Item = &'a str>) -> BTreeMap<String, String> {
    let mut wire_to_internal: BTreeMap<String, String> = BTreeMap::new();
    for name in names {
        wire_to_internal.insert(wire_tool_name(name), name.to_string());
    }
    wire_to_internal
}

/// Provider-side text that may echo a credential: strip it before it can reach
/// a log line, an error message or an event.
///
/// The shapes, the boundary rule and the reason they live one crate down are
/// documented on [`pet_kernel::redact::redact_secrets`], which is the single
/// implementation: the verifier quotes a check's own output and the adapter quotes an
/// endpoint's error body, and two copies of this rule would drift apart.
pub use pet_kernel::redact::redact_secrets;

/// Asks an OpenAI-compatible endpoint what it knows about one model
/// (`GET {base}/models`) and projects the answer onto the two limits.
///
/// This is the third and last declaration source (after an explicit CLI override
/// and the product's model config), so the caller only reaches it when neither of
/// those declared the model. A `None` answer — no listing endpoint, no identified
/// entry, or no limits in its entry — is not a fallback: the run is refused and
/// the refusal names all three sources.
///
/// The listing is read through [`crate::matching`], so the endpoint's own spelling
/// of the model reaches its declaration. When that mapping is not the configured
/// id itself, or when nothing was adopted, the answer is written to stderr as a
/// `pet-providers: GET /models: …` line: which listed entry the configured id
/// became, or every id the endpoint does list and why none of them matched.
///
/// The key is only sent as a bearer header; it is never logged, and a failure of
/// any kind degrades to `None` rather than to a guessed window.
///
/// `credential` is what the request authenticates with — the same value the streaming call
/// uses. A connection that declared [`AuthMode::None`] reaches its local engine's listing
/// with **no** header, which is what makes `/models` work there at all: an engine that never
/// sees a key answers a keyed request with 401 and the listing then degrades to "nothing was
/// declared", which the caller reports as a model nobody declared.
pub async fn discover_model_limits(
    base_url: &str,
    model_id: &str,
    credential: Credential<'_>,
    request_timeout_ms: u64,
) -> Option<ModelLimits> {
    let (declared, _capabilities) =
        discover_model(base_url, model_id, credential, request_timeout_ms).await;
    declared
        .resolved(crate::limits::LimitSource::ProviderMetadata)
        .map(|resolved| resolved.limits)
}

/// The same discovery, keeping **both** facts the listing declared about the model: its
/// window and its capabilities.
///
/// Separate from [`discover_model_limits`] rather than replacing it, because the limits are
/// a refusal when absent and capabilities are not: a listing that declares no window still
/// may declare that this model takes images, and that answer is used on its own. The
/// capability half is read from the entry the model was *identified* as — never from a
/// neighbour — and an unidentified listing declares nothing.
pub async fn discover_model(
    base_url: &str,
    model_id: &str,
    credential: Credential<'_>,
    request_timeout_ms: u64,
) -> (
    crate::limits::DeclaredLimits,
    crate::capabilities::DeclaredCapabilities,
) {
    let builder = reqwest::Client::builder();
    let builder = if request_timeout_ms == 0 {
        builder
    } else {
        builder.timeout(std::time::Duration::from_millis(request_timeout_ms))
    };
    let Some(client) = builder.build().ok() else {
        return (
            crate::limits::DeclaredLimits::default(),
            crate::capabilities::DeclaredCapabilities::default(),
        );
    };
    let url = format!("{}/models", base_url.trim_end_matches('/'));
    let request = credential.authorize(client.get(&url));
    let Some(response) = request.send().await.ok() else {
        return (
            crate::limits::DeclaredLimits::default(),
            crate::capabilities::DeclaredCapabilities::default(),
        );
    };
    if !response.status().is_success() {
        return (
            crate::limits::DeclaredLimits::default(),
            crate::capabilities::DeclaredCapabilities::default(),
        );
    }
    let Some(body): Option<Value> = response.json().await.ok() else {
        return (
            crate::limits::DeclaredLimits::default(),
            crate::capabilities::DeclaredCapabilities::default(),
        );
    };
    let listing = crate::limits::resolve_model_metadata(&body, model_id);
    // Which listed entry the configured id became, or every id the endpoint does
    // list and why none of them was adopted. A discovery that silently answered
    // `None` was the whole reason a real run could not be diagnosed.
    if let Some(line) = listing.diagnostic() {
        eprintln!("pet-providers: GET /models: {line}");
    }
    // Partial on purpose: a listing that states only the window declares only the window, and
    // the derivation of the ceiling happens once, in the resolver.
    (listing.declared(), listing.capabilities())
}

/// One message for a provider failure: status plus (redacted, bounded) body.
///
/// Dropping the body is what made a real 400 undiagnosable: the endpoint's own
/// sentence ("the supported model names are …") is the whole diagnosis.
pub fn provider_failure_message(status: u16, body: &str, api_key: &str) -> String {
    let redacted = redact_secrets(body, api_key);
    let trimmed = redacted.trim();
    if trimmed.is_empty() {
        format!("provider returned HTTP {status} with an empty body")
    } else {
        let snippet: String = trimmed.chars().take(800).collect();
        let ellipsis = if trimmed.chars().count() > 800 {
            "…"
        } else {
            ""
        };
        format!("provider returned HTTP {status}: {snippet}{ellipsis}")
    }
}

impl OpenAiCompatProvider {
    /// Builds a provider from the environment.
    ///
    /// The mode decides whether the environment is read at all:
    ///
    /// * [`AuthMode::Bearer`] (the default) — the key is taken from
    ///   [`OpenAiCompatConfig::api_key_env`], and `None` is returned when it is absent: a
    ///   provider without credentials must not exist as a half-working object that fails at
    ///   call time.
    /// * [`AuthMode::None`] — nothing is read. A key sitting in the environment is **not**
    ///   sent, because the connection said this endpoint wants no credential, and a header
    ///   nobody asked for is a secret handed to whoever is listening.
    pub fn from_env(config: OpenAiCompatConfig) -> Option<OpenAiCompatProvider> {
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
        OpenAiCompatProvider::build(config, api_key)
    }

    /// For tests and local gateways that hand the key over directly. The key is
    /// still only kept in memory.
    ///
    /// A config that declares [`AuthMode::None`] with a key in hand is a contradiction and
    /// `None` is returned: the mode is the statement about what may travel, and this
    /// constructor cannot quietly overrule it.
    pub fn with_key(config: OpenAiCompatConfig, api_key: &str) -> Option<OpenAiCompatProvider> {
        OpenAiCompatProvider::build(config, api_key.to_string())
    }

    /// The constructor for a connection that authenticates nothing
    /// ([`AuthMode::None`]).
    ///
    /// `None` for a config that declares any other mode: a provider that sends no credentials
    /// must have been told by the connection that none are wanted, never by a caller that
    /// forgot to pass a key.
    pub fn without_key(config: OpenAiCompatConfig) -> Option<OpenAiCompatProvider> {
        OpenAiCompatProvider::build(config, String::new())
    }

    /// The **only** place a provider is constructed, so the one pairing rule cannot drift:
    /// [`AuthMode::Bearer`] carries a key, [`AuthMode::None`] carries none, and either
    /// contradiction is refused instead of being sent.
    fn build(config: OpenAiCompatConfig, api_key: String) -> Option<OpenAiCompatProvider> {
        match (config.auth_mode, api_key.trim().is_empty()) {
            (AuthMode::Bearer, true) => return None,
            (AuthMode::None, false) => return None,
            _ => {}
        }
        let timeout = std::time::Duration::from_millis(config.request_timeout_ms);
        let client = crate::transport::model_client(timeout)?;
        Some(OpenAiCompatProvider {
            client,
            provider_id: format!("openai-compatible:{}", config.model_id),
            config,
            api_key,
            refresh_request: None,
        })
    }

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

    /// What this provider's requests authenticate with — the mode from the connection and the
    /// key that mode allows. One answer, read by both request sites.
    fn credential(&self) -> Credential<'_> {
        Credential::for_mode(self.config.auth_mode, &self.api_key)
    }

    fn endpoint(&self) -> String {
        format!("{}/chat/completions", self.config.base_url)
    }

    /// Serializes one message the way Chat Completions expects it.
    ///
    /// A tool round trip only survives a second round if the assistant message
    /// that asked for the call carries `tool_calls` (with the same ids) and the
    /// answering message carries `tool_call_id`. Both are emitted here, together
    /// with the wire spelling of the tool name.
    ///
    /// An image travels as a real image part (D4.5-A9): `content` becomes the array form
    /// — the text part first, then one `image_url` per image, each carrying the bytes as
    /// a data URL. A message with no image keeps the plain string `content` it always had,
    /// so a text-only history is byte-for-byte what it was.
    fn message_body(message: &ChatMessage, reasoning_enabled: bool) -> Value {
        let role = match message.role {
            Role::System => "system",
            Role::User => "user",
            Role::Assistant => "assistant",
            Role::Tool => "tool",
        };
        let mut object = serde_json::json!({"role": role, "content": message.text});
        if !message.images.is_empty() {
            // A data URL per image, exactly as the harness already carries such parts on
            // the legacy path: `data:<mime>;base64,<bytes>`. The mime came from the file's
            // own magic bytes, never from the caller's label.
            let mut parts: Vec<Value> = Vec::with_capacity(message.images.len() + 1);
            if !message.text.is_empty() {
                parts.push(serde_json::json!({"type": "text", "text": message.text}));
            }
            for image in &message.images {
                parts.push(image_part(image));
            }
            object["content"] = Value::Array(parts);
        }
        if message.role == Role::Assistant {
            // Thinking mode: the endpoint requires every assistant turn in the history to
            // hand its reasoning back. Two separate facts decide whether this message
            // carries the field, and they used to be one (D4.5-A4/A5):
            //
            // * the reasoning the model *did* produce belongs to that message and travels
            //   with it forever. A request that asks for no new thinking still sends the
            //   history it was given — the length-recovery request does exactly that, and
            //   the endpoint answered `The reasoning_content in the thinking mode must be
            //   passed back` while this was gated on the request's own setting;
            // * a request that *is* asking for thinking has to carry the field on every
            //   assistant turn, including one that reasoned nothing: an empty string is
            //   the honest value, and omitting it is what the endpoint rejected.
            //
            // Upstream does the same split (`kimi-code-latest`
            // `.../protocol/openai/lower.ts`: `hasReasoningPart || (preserveThinking &&
            // role === 'assistant')`).
            if reasoning_enabled || !message.reasoning.is_empty() {
                object["reasoning_content"] = Value::String(message.reasoning.clone());
            }
        }
        if message.role == Role::Assistant && !message.tool_calls.is_empty() {
            // `content` may be null when the assistant only asked for tools; an
            // empty string is also accepted, but null is what the API sends.
            if message.text.is_empty() {
                object["content"] = Value::Null;
            }
            object["tool_calls"] = Value::Array(
                message
                    .tool_calls
                    .iter()
                    .map(|call| {
                        serde_json::json!({
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": wire_tool_name(&call.name),
                                "arguments": call.arguments,
                            }
                        })
                    })
                    .collect(),
            );
        }
        if message.role == Role::Tool {
            object["tool_call_id"] = Value::String(message.tool_call_id.clone());
        }
        object
    }

    fn body(&self, request: &ProviderRequest) -> Value {
        let messages: Vec<Value> = request
            .messages
            .iter()
            .map(|message| Self::message_body(message, request.reasoning_enabled))
            .collect();
        let tools: Vec<Value> = request
            .tools
            .iter()
            .map(|tool| {
                serde_json::json!({
                    "type": "function",
                    "function": {
                        "name": wire_tool_name(&tool.name),
                        "description": tool.description,
                        "parameters": tool.parameters,
                    }
                })
            })
            .collect();
        let mut body = serde_json::json!({
            "model": request.model_id,
            "messages": messages,
            "stream": true,
            // Without this, an OpenAI-compatible endpoint reports no usage on a
            // streamed response at all: the turn then has no measurement to record
            // and its token budget has nothing to add up.
            "stream_options": {"include_usage": true},
            // The ceiling for one answer was already computed by the caller from
            // the model's declaration and what is left of its window. Clamping it
            // here as well was a silent second ceiling (4 096) that no request ever
            // escaped.
            "max_tokens": request.max_tokens,
        });
        if !tools.is_empty() {
            body["tools"] = Value::Array(tools);
        }
        // 一个决定点：这一条请求在 wire 上要说哪一句关于思考的话。
        //
        // 意图有两个来源，合流在这里：这一轮被降级（`reasoning_enabled == false`，
        // H0-A13）说的是**关**；否则说配置里的档位。合并后的取值再交给方言与模型声明
        // 去表达 —— 降级永远赢过“配置里要 high”，否则一次长度恢复请求会带着 `high`
        // 出去，而它正是为了不再思考才发的。
        let effort = if request.reasoning_enabled {
            self.config.reasoning_effort
        } else {
            // A downgrade must be *expressed in the dialect the endpoint reads*, not
            // merely recorded. An empty `reasoning` object was both unreadable to an
            // OpenAI-compatible endpoint and a claim the adapter could not back
            // (H0-A13): every endpoint ignored it, so "thinking is off" was never true.
            ReasoningEffort::None
        };
        match self.config.reasoning_dialect {
            // 有档位的方言：`none` 与 low/minimal/medium/high/xhigh/max 是同一个字段的不同取值。模型没
            // 声明过的取值不写（声明判断在 `wire_effort` 里），而 `none` 不需要声明 ——
            // 关思考是任何模型都读得懂的一句话。
            ReasoningDialect::OpenAiEffort => {
                if let Some(spelling) = self.config.wire_effort(effort) {
                    body["reasoning_effort"] = Value::String(spelling.to_string());
                }
            }
            // DeepSeek 风格的方言：关的那一句是 `thinking.type = "disabled"`；
            // 声明过的档位写成 `thinking.type = "enabled"` + `reasoning_effort`。
            ReasoningDialect::ThinkingType => {
                if effort == ReasoningEffort::None {
                    body["thinking"] = serde_json::json!({"type": "disabled"});
                } else if let Some(spelling) = self.config.wire_effort(effort) {
                    body["thinking"] = serde_json::json!({"type": "enabled"});
                    body["reasoning_effort"] = Value::String(spelling.to_string());
                }
            }
            // No declared spelling: writing an object the endpoint ignores would be
            // the placeholder again under a different name. The provider reports the
            // downgrade as unsupported instead, and the turn's record says the
            // thinking was asked to stop and could not be.
            ReasoningDialect::Unsupported => {}
        }
        body
    }

    /// The wire body this request is sent as, exposed so a recorded fixture can be
    /// held to it byte for byte.
    ///
    /// One implementation: [`OpenAiCompatProvider::body`] is what the adapter posts, and
    /// this is a name for it at the crate boundary. A replay that built its own body
    /// would agree with itself and prove nothing.
    pub fn encode_body(&self, request: &ProviderRequest) -> Value {
        self.body(request)
    }

    /// Decodes one **recorded** response body through the same accumulator the live
    /// stream uses.
    ///
    /// The bytes are the endpoint's own bytes — the fixture stores what arrived, not what
    /// this build parsed — so a replay exercises the framing, the deltas, the tool-call
    /// assembly, the usage report and the `[DONE]` requirement exactly as a socket would.
    /// The three bounds are the configured ones: a recorded stream that a live stream
    /// would have refused is refused here too.
    pub fn decode_recorded(
        &self,
        request: &ProviderRequest,
        body: &str,
        sink: &mut dyn ProviderSink,
    ) -> Result<ProviderOutcome, StreamFault> {
        let wire_to_internal = wire_tool_names(request.tools.iter().map(|tool| tool.name.as_str()));
        decode_recorded_stream(
            body,
            &wire_to_internal,
            StreamBounds {
                line: self.config.max_stream_line_bytes,
                response: self.config.max_stream_bytes,
            },
            sink,
        )
    }
}

/// Turns one recorded response body into the outcome the live stream would have produced.
///
/// The loop is the adapter's own (push the bytes, split lines, absorb them, read the tail,
/// then `finish`), with the socket removed: nothing here can read from anywhere but the
/// string it was given. That is why a replay is an honest test of the decode chain rather
/// than a second decoder written for tests.
pub fn decode_recorded_stream(
    body: &str,
    wire_to_internal: &BTreeMap<String, String>,
    bounds: StreamBounds,
    sink: &mut dyn ProviderSink,
) -> Result<ProviderOutcome, StreamFault> {
    let mut accumulator = StreamAccumulator {
        wire_to_internal: wire_to_internal.clone(),
        ..StreamAccumulator::default()
    };
    let mut frames = FrameReader::with_terminator(SSE_TERMINATOR);
    let mut buffer = LineBuffer::new(bounds);
    if let Err(hit) = buffer.push(body.as_bytes()) {
        return Err(bound_fault(&hit));
    }
    let mut terminated = false;
    while let Some(line) = buffer.next_line() {
        if absorb_line(&mut frames, &mut accumulator, sink, &line) {
            terminated = true;
            break;
        }
        if let Err(hit) = buffer.check_event(&frames) {
            return Err(bound_fault(&hit));
        }
    }
    if !terminated {
        if let Some(rest) = buffer.take_rest() {
            absorb_line(&mut frames, &mut accumulator, sink, &rest);
        }
    }
    accumulator.finish(sink)
}

/// One of the three stream bounds, as the fault the adapter would have reported.
fn bound_fault(hit: &BoundHit) -> StreamFault {
    StreamFault {
        class: hit.class(),
        stage: hit.stage(),
        message: staged_failure(hit.stage(), hit.refusal()),
    }
}

impl OpenAiCompatProvider {
    /// The **only** place this adapter builds a `ProviderError`.    ///
    /// Every text that can reach a log line, an event or the UI passes through
    /// here, so redaction cannot be forgotten at one exit while being applied at
    /// the others. A unit test asserts that no other `ProviderError::new(` exists
    /// in this file.
    fn failed(&self, class: ProviderErrorClass, text: impl Into<String>) -> ProviderError {
        ProviderError::new(class, redact_secrets(&text.into(), &self.api_key))
    }

    /// A failure that names the step it came from, what had already been measured, and
    /// how much of the caller's request budget it spent (H0-A10, H0-A20).
    ///
    /// Every exit that has those three facts passes them here rather than leaving them in
    /// the message: a caller that has to parse prose to learn which stage failed is the
    /// condition this exists to end.
    fn failed_at(
        &self,
        class: ProviderErrorClass,
        stage: Stage,
        observed: &Usage,
        attempts: u32,
        text: impl Into<String>,
    ) -> ProviderError {
        crate::transport::failed_at(&self.api_key, class, stage, observed, attempts, text)
    }

    /// Turns the stream's own refusal into this attempt's error, carrying what the
    /// attempt had already observed.
    ///
    /// The usage is the fact worth keeping: a stream that reported 11 input tokens and
    /// then broke is not a request of unknown cost, and booking it as "http error, no
    /// body" threw away a measurement that had arrived (H0-A20).
    fn refuse(&self, fault: StreamFault, observed: &Usage, attempts: u32) -> ProviderError {
        self.failed_at(
            fault.class,
            fault.stage,
            observed,
            attempts,
            with_observed_usage(fault.message, observed),
        )
    }

    fn prepare_post(
        &self,
        target: reqwest::Url,
        body: &Value,
    ) -> Result<reqwest::Request, ProviderError> {
        self.credential()
            .authorize(self.client.post(target))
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
        // The `Retry-After` header is copied out before the body read takes the
        // response; the classification itself waits for the body, because a spent
        // quota and a content refusal are conditions inside it and the status line
        // cannot tell either apart from a rate limit or a malformed request.
        let retry_after = response
            .headers()
            .get(reqwest::header::RETRY_AFTER)
            .and_then(|value| value.to_str().ok())
            .map(str::to_owned);
        // The body carries the endpoint's own diagnosis; keep it (bounded and
        // redacted) instead of reducing everything to "HTTP 400". Bounded means the
        // read stops at the snippet's own ceiling — draining an error page to keep
        // 4 KiB of it made the endpoint's size the client's problem.
        let (raw, cut) = read_error_body(response).await;
        let text = String::from_utf8_lossy(&raw);
        let verdict = classify_failure(status.as_u16(), retry_after.as_deref(), &text);
        let mut message = staged_failure(
            Stage::Header,
            provider_failure_message(status.as_u16(), &text, &self.api_key),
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
            stage: Stage::Header,
        })
    }
}

impl Provider for OpenAiCompatProvider {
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
        self.config.reasoning_dialect.capability()
    }

    fn dispatch_accounting(&self) -> pet_kernel::ports::DispatchAccounting {
        pet_kernel::ports::DispatchAccounting::PerDispatch
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            let _ = pet_kernel::ports::ATTEMPT_LEDGER.try_with(|ledger| ledger.enter_transport());
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            if request.model_id.trim().is_empty() {
                // A request that names no model is not a request. Refusing here is
                // what stops a fake default name from quietly standing in for the
                // model the user configured.
                return Err(self.failed(
                    ProviderErrorClass::Internal,
                    "no model id for this request: pass --model <id> (or set the \n provider's model in the product config)",
                ));
            }
            let wire_to_internal =
                wire_tool_names(request.tools.iter().map(|tool| tool.name.as_str()));
            let mut request = request;
            // Bounded retries, and only for the classes that say "the endpoint
            // never pronounced on this request" (429, 5xx, transport). A 400, a
            // 404, a bad credential or a protocol violation is a verdict: asking
            // the identical question again spends the identical answer.
            //
            // Two bounds come from the caller and are not this adapter's to exceed
            // (H0-A10, H0-A11): `attempts_remaining` is what is left of the turn's own
            // request budget — a retry is a request on the wire, so it spends one — and
            // `deadline_ms` is the wall clock the whole call has, retries and backoff
            // waits included.
            let Some(mut budget) =
                AttemptBudget::plan(request.attempts_remaining, request.deadline_ms)
            else {
                return Err(self.failed(ProviderErrorClass::Internal, NO_ATTEMPT_ALLOWED));
            };
            // The attempt ledger and its two bounds are the *call's*, so they are written
            // once for every adapter (`crate::transport::exchange`): a cancel token wins
            // over a deadline, a deadline wins over a retry, and a retry only happens for
            // the classes that say the endpoint never pronounced on this request.
            // Construction is not an attempt (I2): the body is built before the attempt is
            // claimed, so an encoder that refuses spends nothing and keeps its own stage.
            // Chat Completions can express every history this kernel holds, so that refusal
            // cannot happen here — the body still goes through the same one path
            // (`crate::transport::Bodies`) so a hook and no hook differ only in *when* the
            // body is re-read.
            let encode =
                |request: &ProviderRequest| -> Result<Value, String> { Ok(self.body(request)) };
            let mut bodies = crate::transport::Bodies::new(None);
            loop {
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

                let mut accumulator = StreamAccumulator {
                    wire_to_internal: wire_to_internal.clone(),
                    ..StreamAccumulator::default()
                };
                let bounds = StreamBounds {
                    line: self.config.max_stream_line_bytes,
                    response: self.config.max_stream_bytes,
                };
                let read = tokio::select! {
                    biased;
                    _ = cancel.cancelled() => {
                        return Err(ProviderError::cancelled()
                            .with_observed_usage(&accumulator.usage)
                            .with_attempts(budget.made()));
                    }
                    _ = budget.until_deadline() => {
                        return Err(crate::transport::deadline_error(
                            &self.api_key,
                            budget.deadline_ms(),
                            &accumulator.usage,
                            budget.made(),
                        ));
                    }
                    result = stream::read(response, bounds, &mut accumulator, sink) => result,
                };
                let observed = accumulator.usage.clone();
                let safe = !accumulator.has_visible_output();
                match read.and_then(|()| accumulator.finish(sink)) {
                    Ok(mut outcome) => {
                        outcome.attempts = budget.made();
                        return Ok(outcome);
                    }
                    Err(fault) if safe && fault.class.is_retryable() => {
                        crate::transport::retry_before_output(
                            &self.api_key,
                            &mut budget,
                            &cancel,
                            AttemptFailure {
                                class: fault.class,
                                stage: fault.stage,
                                message: fault.message,
                                retry_after: None,
                            },
                        )
                        .await?;
                    }
                    Err(fault) => return Err(self.refuse(fault, &observed, budget.made())),
                }
            }
        })
    }
}

/// The step of one attempt a failure happened in.
///
/// Re-exported from the kernel (H0-A20) so the fact the adapter records is the same
/// type the loop reads: a stage that only existed inside this crate would have to be
/// re-parsed out of a message at the boundary, which is what the old code did.
pub use pet_kernel::ports::ProviderErrorStage as Stage;

/// The terminator payload, without its `data:` prefix.
const SSE_TERMINATOR: &str = "[DONE]";

/// Applies one SSE line to the accumulator, answering whether it was the
/// terminator.
///
/// The terminator is recorded here and nowhere else: `finish` reads that record, so
/// "the stream completed" has exactly one source. A line that turns out not to be a
/// readable value does not end anything here either — it *poisons* the accumulator,
/// and `finish` is where that poisons the whole response (H0-A08).
///
/// The framing (which bytes form an event) is [`FrameReader`]'s; what a payload *means*
/// is this adapter's, and that is the whole of the difference between this protocol and
/// the next one.
fn absorb_line(
    frames: &mut FrameReader,
    accumulator: &mut StreamAccumulator,
    sink: &mut dyn ProviderSink,
    line: &str,
) -> bool {
    let frame = frames.feed(line);
    if frame.is_valid_chunk() {
        // The framing layer's word for "the model is still producing" — the
        // loop's idle watchdog listens for exactly this (and for the deltas
        // below), never for keep-alive traffic.
        sink.on_wire_event();
    }
    match frame {
        Frame::Nothing => false,
        Frame::Terminated { leftover } => {
            if let Some(leftover) = leftover {
                accumulator.refuse(format!(
                    "an SSE event's data lines never formed a JSON value before [DONE]: {}",
                    snippet(&leftover)
                ));
            }
            accumulator.mark_done();
            true
        }
        Frame::Payload(payload) => match serde_json::from_str::<Value>(&payload) {
            Ok(value) => {
                accumulator.apply(&value, sink);
                false
            }
            Err(_) => {
                accumulator.refuse(format!(
                    "an SSE data line is not a JSON value: {}",
                    snippet(&payload)
                ));
                false
            }
        },
        Frame::Malformed(reason) => {
            accumulator.refuse(reason);
            false
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub enum SseEvent {
    Chunk(Value),
    Done,
    /// A complete `data:` line whose payload is not a value this adapter can read.
    ///
    /// Not `Ignored`: "the endpoint sent something unreadable" and "the endpoint sent
    /// a keep-alive" are different facts, and filing the first as the second is how a
    /// broken stream used to complete as an ordinary answer (H0-A08).
    Malformed(String),
}

/// Parses one complete SSE line as if it were the whole event — the shape every
/// well-behaved endpoint sends. `data: [DONE]` is the terminator; comment lines,
/// `event:`/`id:`/`retry:` lines and empty lines carry no content and are ignored.
///
/// A payload that is not a value is [`SseEvent::Malformed`] here, which is the
/// question this helper is asked; a payload that may be the *first half* of a value
/// is [`FrameReader`]'s business, and only it can tell the two apart.
pub fn parse_sse_line(line: &str) -> Option<SseEvent> {
    let line = line.trim_end_matches(['\r', '\n']);
    if line.is_empty()
        || line.starts_with(':')
        || line.starts_with("event:")
        || line.starts_with("id:")
        || line.starts_with("retry:")
    {
        return None;
    }
    let payload = line.strip_prefix("data:")?.trim();
    if payload.is_empty() {
        return None;
    }
    if payload == SSE_TERMINATOR {
        return Some(SseEvent::Done);
    }
    Some(match serde_json::from_str::<Value>(payload) {
        Ok(value) => SseEvent::Chunk(value),
        Err(_) => SseEvent::Malformed(format!(
            "an SSE data line is not a JSON value: {}",
            snippet(payload)
        )),
    })
}

/// Accumulates streamed chunks into a whole message plus usage.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StreamAccumulator {
    pub text: String,
    pub reasoning: String,
    pub tool_calls: BTreeMap<u32, ToolCallDraft>,
    pub finish_reason: Option<FinishReason>,
    pub usage: Usage,
    /// Whether the stream's own terminator (`data: [DONE]`) arrived. Set only by
    /// [`StreamAccumulator::mark_done`], which only [`absorb_line`] calls.
    pub saw_done: bool,
    /// Whether the usage object arrived after the finish reason, which is where an
    /// `include_usage` stream puts it.
    #[serde(default)]
    pub usage_after_finish: bool,
    /// Wire name → internal name for the request this stream belongs to.
    #[serde(skip)]
    pub wire_to_internal: BTreeMap<String, String>,
    #[serde(default)]
    pub content: ContentNormalizer,
    #[serde(default)]
    pub reasoning_from_native: bool,
    /// A sticky refusal caused by the stream's own bytes (H0-A08/A22).
    ///
    /// Set by [`StreamAccumulator::refuse`] and read only by
    /// [`StreamAccumulator::finish`], which refuses the whole response before any tool
    /// callback fires. "Sticky" is the point: a later well-formed frame does not clear
    /// it, because an answer assembled across bytes that did not all parse is not the
    /// answer the model gave.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub fault: Option<String>,
    /// The first refusal was an explicit server failure before any output.
    #[serde(skip)]
    pub server_error: bool,
}

impl StreamAccumulator {
    fn has_visible_output(&self) -> bool {
        !self.text.is_empty()
            || !self.reasoning.is_empty()
            || !self.tool_calls.is_empty()
            || self.usage.is_measured()
    }

    fn before_output(&self) -> bool {
        !self.has_visible_output() && self.fault.is_none()
    }

    fn emit_content(&mut self, kind: ContentKind, text: String, sink: &mut dyn ProviderSink) {
        if text.is_empty() {
            return;
        }
        match kind {
            ContentKind::Answer => {
                self.text.push_str(&text);
                sink.on_text(&text);
            }
            ContentKind::Reasoning => {
                if !self.reasoning_from_native {
                    self.reasoning.push_str(&text);
                    sink.on_reasoning(&text);
                }
            }
        }
    }

    /// Records a refusal caused by the stream's own bytes. The first one wins.
    pub fn refuse(&mut self, reason: impl Into<String>) {
        if self.fault.is_none() {
            self.fault = Some(reason.into());
        }
    }

    pub fn apply(&mut self, chunk: &Value, sink: &mut dyn ProviderSink) {
        // The endpoint's own refusal, sent inside a `200`. It carries no `choices`,
        // which is exactly why it used to be dropped (H0-A08).
        if let Some(error) = chunk.get("error").filter(|value| !value.is_null()) {
            if self.before_output() {
                self.server_error = chunk.get("usage").is_none_or(Value::is_null)
                    && chunk.get("choices").is_none_or(|choices| {
                        choices.is_null() || choices.as_array().is_some_and(Vec::is_empty)
                    })
                    && crate::retry::class_from_error_object(error).is_none()
                    && ["type", "code"].iter().any(|key| {
                        matches!(
                            error.get(key).and_then(Value::as_str),
                            Some("server_error" | "upstream_error")
                        )
                    });
            }
            self.refuse(format!(
                "the provider reported an error inside the stream: {}",
                stream_error_text(error)
            ));
            return;
        }
        if let Some(usage) = chunk.get("usage") {
            let measured = usage.is_object()
                && [
                    "prompt_tokens",
                    "completion_tokens",
                    "prompt_cache_hit_tokens",
                    "prompt_cache_miss_tokens",
                ]
                .iter()
                .any(|name| usage.get(name).and_then(Value::as_u64).is_some())
                || usage
                    .get("prompt_tokens_details")
                    .and_then(|details| details.get("cached_tokens"))
                    .and_then(Value::as_u64)
                    .is_some()
                || usage
                    .get("completion_tokens_details")
                    .and_then(|details| details.get("reasoning_tokens"))
                    .and_then(Value::as_u64)
                    .is_some();
            if measured {
                self.absorb_usage(usage);
                sink.on_usage(self.usage.clone());
            }
        }
        let Some(choices) = chunk.get("choices").and_then(|value| value.as_array()) else {
            return;
        };
        let mut conflict: Option<String> = None;
        for choice in choices {
            // One request asks for one candidate (`n` is never sent), so a second
            // candidate is not a choice this layer may make: both deltas used to be
            // appended to the same buffer, which produced text no candidate ever said
            // (H0-A22).
            let index = choice
                .get("index")
                .and_then(|value| value.as_u64())
                .unwrap_or(0);
            if index != 0 {
                self.refuse(format!(
                    "the response carried choice index {index} beside the selected candidate \
                     (index 0); this adapter asks for one candidate and will not pick or \
                     concatenate several"
                ));
                continue;
            }
            if let Some(reason) = choice.get("finish_reason").and_then(|value| value.as_str()) {
                self.finish_reason = Some(map_finish_reason(reason));
            }
            let Some(delta) = choice.get("delta") else {
                continue;
            };
            if let Some(reasoning) = delta
                .get("reasoning_content")
                .and_then(|value| value.as_str())
                .filter(|text| !text.is_empty())
                .or_else(|| {
                    delta
                        .get("reasoning")
                        .and_then(|value| value.as_str())
                        .filter(|text| !text.is_empty())
                })
            {
                if self.reasoning.is_empty() {
                    self.reasoning_from_native = true;
                }
                if self.reasoning_from_native {
                    self.reasoning.push_str(reasoning);
                    sink.on_reasoning(reasoning);
                }
            }
            if let Some(text) = delta.get("content").and_then(|value| value.as_str()) {
                for (kind, piece) in self.content.push(text, !self.text.is_empty()) {
                    self.emit_content(kind, piece, sink);
                }
            }
            if let Some(calls) = delta.get("tool_calls").and_then(|value| value.as_array()) {
                for call in calls {
                    let index = call
                        .get("index")
                        .and_then(|value| value.as_u64())
                        .unwrap_or(0) as u32;
                    let entry = self.tool_calls.entry(index).or_insert(ToolCallDraft {
                        call_index: index,
                        tool_name: String::new(),
                        arguments: Value::Null,
                    });
                    if let Some(name) = call
                        .get("function")
                        .and_then(|function| function.get("name"))
                        .and_then(|value| value.as_str())
                    {
                        // Endpoints repeat the name in later fragments, and some send it
                        // empty once it is known. Writing the empty repeat made a real
                        // name unrecoverable (H0-A22); a *different* name for the same
                        // call index is a contradiction this layer cannot resolve.
                        if !name.is_empty() {
                            if entry.tool_name.is_empty() {
                                entry.tool_name = name.to_string();
                            } else if entry.tool_name != name {
                                let seen = entry.tool_name.clone();
                                conflict = Some(format!(
                                    "tool call index {index} was named {seen:?} and then {name:?}: \
                                     one call cannot be two tools, and its arguments cannot be \
                                     attributed to either"
                                ));
                            }
                        }
                    }
                    if let Some(fragment) = call
                        .get("function")
                        .and_then(|function| function.get("arguments"))
                        .and_then(|value| value.as_str())
                    {
                        let mut combined = match &entry.arguments {
                            Value::Null => String::new(),
                            other => other.as_str().unwrap_or("").to_string(),
                        };
                        combined.push_str(fragment);
                        entry.arguments = Value::String(combined);
                    }
                }
            }
        }
        if let Some(conflict) = conflict {
            self.refuse(conflict);
        }
    }

    /// Reads one `usage` object into the accumulator.
    ///
    /// Only fields this wire format documents are read — `prompt_tokens`,
    /// `completion_tokens`, `prompt_tokens_details.cached_tokens`,
    /// `completion_tokens_details.reasoning_tokens`, and the
    /// `prompt_cache_hit_tokens`/`prompt_cache_miss_tokens` pair the DeepSeek /
    /// Moonshot endpoints send instead. Everything else stays in `raw` for a report,
    /// and nothing is invented for a field the endpoint did not send.
    fn absorb_usage(&mut self, usage: &Value) {
        let previous = self.usage.clone();
        let field = |name: &str| usage.get(name).and_then(Value::as_u64);
        let hit = field("prompt_cache_hit_tokens");
        let miss = field("prompt_cache_miss_tokens");
        // `prompt_tokens` is the whole input, hit and miss together, so it wins when
        // present; the pair is only used to reconstruct the total when it is absent.
        let input_tokens = match field("prompt_tokens") {
            Some(total) => Some(total),
            None => match (hit, miss) {
                (Some(hit), Some(miss)) => Some(hit + miss),
                (Some(hit), None) => Some(hit),
                (None, Some(miss)) => Some(miss),
                (None, None) => None,
            },
        };
        // Cached input is a *subset* of the input (rule L3). A provider whose own
        // numbers contradict that has no usable cache observation: dropping it keeps
        // the raw object for a reader instead of clamping a number into looking sane.
        let cached = usage
            .get("prompt_tokens_details")
            .and_then(|details| details.get("cached_tokens"))
            .and_then(Value::as_u64)
            .or(hit)
            .filter(|cached| Some(*cached) <= input_tokens)
            .or(previous.cached_input_tokens);
        let reasoning = usage
            .get("completion_tokens_details")
            .and_then(|details| details.get("reasoning_tokens"))
            .and_then(Value::as_u64)
            .or(previous.reasoning_tokens);
        self.usage_after_finish = self.finish_reason.is_some();
        self.usage = Usage::reported(
            input_tokens.unwrap_or(previous.input_tokens),
            field("completion_tokens").unwrap_or(previous.output_tokens),
        )
        .with_cached(cached)
        .with_reasoning(reasoning)
        .with_raw(usage.clone());
    }

    /// Records that the stream's own terminator (`data: [DONE]`) arrived.
    ///
    /// [`StreamAccumulator::finish`] is the only reader, so "the message completed"
    /// has one source and the HTTP body ending can never stand in for it.
    pub fn mark_done(&mut self) {
        self.saw_done = true;
    }

    /// Finalizes the message, emitting completed tool calls to the sink.
    ///
    /// Three things can refuse the message outright, and all three do so **before**
    /// any tool callback fires:
    ///
    /// * the terminator never arrived — an ended body is a truncated answer, not a
    ///   finished one ([`ProviderErrorClass::Transport`], matching the upstream
    ///   `STREAM_CLOSED` classification);
    /// * a call's arguments never became a JSON object — the wire carries them as a
    ///   string, and a fragment is not an argument set
    ///   ([`ProviderErrorClass::MalformedToolCall`]: the request was fine, the model's
    ///   own output was not, and the loop decides whether one bounded retry is allowed);
    /// * calls arrived with no `finish_reason`, so nothing declared the call set
    ///   complete ([`ProviderErrorClass::Protocol`]; tools are the one thing not
    ///   inferred from silence).
    ///
    /// The one declared truncation is `finish_reason=length`: there the provider has
    /// *said* it was cut off, so the reason survives and the unusable calls are
    /// pruned instead of failing the turn — the loop's bounded continuation is the
    /// right answer to a declared truncation, and its pruned calls are never
    /// dispatched (upstream: `stopReason !== 'length'` guards its `MALFORMED_RESPONSE`).
    ///
    /// A call naming a tool this request never declared is a **refusal**, not a
    /// passthrough: letting an invented name through would dispatch whatever the
    /// registry happens to match, and the wire spelling is not the internal name
    /// anyway.
    pub fn finish(mut self, sink: &mut dyn ProviderSink) -> Result<ProviderOutcome, StreamFault> {
        // A refusal caused by the stream's own bytes comes first: it is the most
        // specific thing that happened, and it must be read *before* the missing
        // terminator so a broken frame is not reported as a short answer. Both refuse
        // the response before any tool callback fires (H0-A08/A22).
        if let Some(fault) = self.fault.take() {
            if self.server_error && self.before_output() {
                return Err(StreamFault {
                    class: ProviderErrorClass::ServerError,
                    stage: Stage::Stream,
                    message: staged_failure(Stage::Stream, fault),
                });
            }
            return Err(StreamFault::protocol(fault));
        }
        if !self.saw_done {
            return Err(StreamFault::transport(
                "the provider stream ended without its [DONE] terminator: the answer was \
                 truncated, not finished",
            ));
        }
        for (kind, piece) in self.content.finish() {
            self.emit_content(kind, piece, sink);
        }
        if self.usage.is_measured() && self.usage_after_finish {
            // `include_usage` puts the usage object after the finish reason, which is
            // what `provider_stream_final` names. Usage that arrived earlier is a
            // plain report.
            self.usage = self
                .usage
                .clone()
                .with_source(UsageSource::ProviderStreamFinal);
        }
        // Two passes on purpose. Every call is read before any is reported, so a set
        // containing one unusable call dispatches none of them: a half-run parallel
        // round is a state the turn cannot recover from honestly.
        let mut accepted = Vec::new();
        let mut refused = Vec::new();
        for (_, mut draft) in std::mem::take(&mut self.tool_calls) {
            // The model answers with the wire spelling; everything above this line
            // speaks the contract's names. Mapped first so a refusal names the tool
            // the loop knows.
            let wire_name = draft.tool_name.clone();
            // A name this request never declared is not dispatched — but it must not end
            // the turn either. The loop already records an unknown tool as a synthetic
            // refusal and keeps going (`crates/pet-loop/src/lib.rs`, the unknown-tool
            // arm); a hard error here turned one invented name into a dead task and 40
            // wasted requests (`evidence/45/d1-coding/runs/d1c-s1`). The prefix makes the
            // name unmatchable, so nothing is dispatched by accident.
            let tool_name = match self.wire_to_internal.get(&wire_name).cloned() {
                Some(internal) => internal,
                None => format!("{UNDECLARED_TOOL_PREFIX}{wire_name}"),
            };
            match call_arguments(std::mem::take(&mut draft.arguments)) {
                Ok(arguments) => accepted.push(ToolCallDraft {
                    call_index: draft.call_index,
                    tool_name,
                    arguments,
                }),
                Err(reason) => refused.push(format!("tool call {tool_name:?}: {reason}")),
            }
        }
        let truncated = self.finish_reason == Some(FinishReason::Length);
        if !refused.is_empty() {
            if !truncated {
                // Its own class: the turn may answer this by asking once more with a
                // note, which is a decision only the loop can make (D4.5-PROTOCOL-RETRY).
                return Err(StreamFault::malformed_call(refused.join("; ")));
            }
            // A declared truncation is not a protocol failure, but a pruned call is
            // still something that happened: name it rather than dropping it silently.
            sink.on_pruned_tool_calls(refused.len());
            for reason in &refused {
                eprintln!("pet-providers: pruned under finish_reason=length: {reason}");
            }
        }
        let finish_reason =
            match self.finish_reason {
                Some(reason) => reason,
                // `[DONE]` with no reason and no calls: the terminator is what ends a text
                // message, and there is nothing left to infer.
                None if accepted.is_empty() => FinishReason::Stop,
                // `[DONE]` with no reason but calls: silence is not a declaration that the
                // call set is complete, and a `tool_use` default would be the adapter
                // inventing permission to run side effects.
                None => return Err(StreamFault::protocol(
                    "the provider stream carried tool calls but no finish_reason: the call set \
                     is not declared complete",
                )),
            };
        for draft in &accepted {
            sink.on_tool_call(draft.clone());
        }
        sink.on_usage(self.usage.clone());
        Ok(ProviderOutcome {
            finish_reason,
            usage: self.usage,
            text: self.text,
            reasoning: self.reasoning,
            tool_calls: accepted,
            // Filled in by `Provider::stream`, which is the only place that knows how
            // many HTTP attempts this call spent (H0-A10).
            attempts: 1,
        })
    }
}

/// Why a stream could not be completed, with the class its error exit carries.
///
/// Defined once for every adapter in [`crate::fault`]: the three shapes ("the body ended",
/// "not a protocol I can honour", "the model's own call was unreadable") are properties of
/// a *call*, not of a vendor. Re-exported here so the two names that were public before
/// (`pet_providers::StreamFault` and `pet_providers::openai::StreamFault`) still resolve.
pub use crate::fault::StreamFault;

/// The most of an error body this adapter reads.
///
/// The snippet a user sees is 800 characters; 4 KiB is the same ceiling the previous
/// build *displayed*, now applied to the read. An endpoint's error page is not a
/// reason to hold its whole size in memory: the read stops here, the truncation is
/// stated, and dropping the response closes the connection (H0-A19).
pub const MAX_ERROR_BODY_BYTES: usize = 4_096;

/// Why an error body stopped short of its own end.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BodyCut {
    /// The read reached [`MAX_ERROR_BODY_BYTES`]; the rest was never read.
    AtBound,
    /// The body ended before its declared length, so the text is a fragment.
    Incomplete,
}

/// Reads at most [`MAX_ERROR_BODY_BYTES`] of an error response.
///
/// Answers the bytes and, when they are not the whole body, why: a snippet presented
/// as the endpoint's complete message is a false fact even when the snippet is right.
/// A body that dies mid-read still leaves whatever arrived — a partial diagnosis beats
/// no diagnosis.
pub(crate) async fn read_error_body(response: reqwest::Response) -> (Vec<u8>, Option<BodyCut>) {
    let mut body: Vec<u8> = Vec::new();
    let mut cut = None;
    let mut stream = response.bytes_stream();
    while let Some(chunk) = stream.next().await {
        let Ok(chunk) = chunk else {
            cut = Some(BodyCut::Incomplete);
            break;
        };
        if body.len() + chunk.len() > MAX_ERROR_BODY_BYTES {
            body.extend_from_slice(&chunk[..MAX_ERROR_BODY_BYTES - body.len()]);
            cut = Some(BodyCut::AtBound);
            break;
        }
        body.extend_from_slice(&chunk);
    }
    (body, cut)
}

/// The endpoint's own words from an `{"error": …}` frame.
///
/// OpenAI-compatible endpoints spell this as `{"error": {"message": …}}`; some send a
/// bare string, and a proxy in front of them may send anything. All three are quoted
/// (bounded) rather than reduced to "the provider sent an error".
fn stream_error_text(error: &Value) -> String {
    let text = error
        .get("message")
        .and_then(Value::as_str)
        .map(str::to_string)
        .or_else(|| error.as_str().map(str::to_string))
        .unwrap_or_else(|| {
            let kind = error
                .get("type")
                .or_else(|| error.get("code"))
                .and_then(Value::as_str);
            match kind {
                Some(kind) => format!("{kind}: {}", snippet(&error.to_string())),
                None => snippet(&error.to_string()),
            }
        });
    snippet(&text)
}

/// The argument object one streamed call carries, or the reason it cannot be used.
///
/// An absent or empty payload is `{}`: nothing was cut off, and an empty payload has
/// exactly one reading. Anything else has to be a JSON *object* — a placeholder like
/// `{"unparsed": "…"}` is still a dispatchable call, which is the thing that must not
/// exist.
fn call_arguments(raw: Value) -> Result<Value, String> {
    let text = match raw {
        Value::Null => return Ok(Value::Object(Default::default())),
        Value::String(text) => text,
        other => return Err(not_an_object(&other)),
    };
    if text.trim().is_empty() {
        return Ok(Value::Object(Default::default()));
    }
    match serde_json::from_str::<Value>(&text) {
        Ok(object @ Value::Object(_)) => Ok(object),
        Ok(other) => Err(not_an_object(&other)),
        Err(error) => Err(format!(
            "arguments never completed a JSON object ({error}); received: {}",
            snippet(&text)
        )),
    }
}

fn not_an_object(value: &Value) -> String {
    format!(
        "arguments are not a JSON object; received: {}",
        snippet(&value.to_string())
    )
}

/// Bounded so a refusal stays readable (and does not copy a whole answer into an
/// error message).
fn snippet(text: &str) -> String {
    let trimmed = text.trim();
    let kept: String = trimmed.chars().take(200).collect();
    if trimmed.chars().count() > 200 {
        format!("{kept}…")
    } else {
        kept
    }
}

fn map_finish_reason(reason: &str) -> FinishReason {
    match reason {
        "length" => FinishReason::Length,
        "tool_calls" | "tool_use" => FinishReason::ToolUse,
        "content_filter" => FinishReason::ContentFilter,
        "stop" => FinishReason::Stop,
        _ => FinishReason::Error,
    }
}

/// The exact JSON body shape a request will use. Exposed for tests so the wire
/// contract can be asserted without a network call.
pub fn request_body_for_test(provider: &OpenAiCompatProvider, request: &ProviderRequest) -> Value {
    provider.encode_body(request)
}

pub fn sample_request() -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".to_string(),
        provider_id: "openai-compatible:test".to_string(),
        model_id: "test-model".to_string(),
        messages: vec![ChatMessage::new(Role::User, "hi")],
        tools: vec![],
        max_tokens: 256,
        reasoning_enabled: true,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::ports::RecordingSink;

    /// An accumulator that has seen its `[DONE]`.
    ///
    /// `finish` refuses anything else, so a unit test about content has to say out
    /// loud that its stream was terminated. Termination itself is asserted here and
    /// end-to-end in `tests/stream_termination.rs`.
    fn terminated(accumulator: StreamAccumulator) -> StreamAccumulator {
        StreamAccumulator {
            saw_done: true,
            ..accumulator
        }
    }

    #[test]
    fn sse_lines_are_parsed_and_comments_ignored() {
        assert!(parse_sse_line(": keep-alive").is_none());
        assert!(parse_sse_line("event: message").is_none());
        assert!(parse_sse_line("\r\n").is_none());
        assert_eq!(parse_sse_line("data: [DONE]\r\n"), Some(SseEvent::Done));
        assert!(matches!(
            parse_sse_line(r#"data: {"choices":[]}"#),
            Some(SseEvent::Chunk(_))
        ));
        // Not "ignored": a payload that is not a value is the thing this line says it
        // is, and H0-A08 exists because the two were filed together.
        assert!(matches!(
            parse_sse_line("data: not json"),
            Some(SseEvent::Malformed(_))
        ));
    }

    /// One event may span several `data:` lines; the payload is their values joined by
    /// newlines, dispatched by the blank line (H0-A21).
    #[test]
    fn data_lines_up_to_a_blank_line_are_one_event() {
        let mut frames = FrameReader::with_terminator(SSE_TERMINATOR);
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        assert!(!absorb_line(
            &mut frames,
            &mut accumulator,
            &mut sink,
            "data: {\"choices\":"
        ));
        assert!(!absorb_line(
            &mut frames,
            &mut accumulator,
            &mut sink,
            "data: [{\"delta\":{\"content\":\"split\"}}]}"
        ));
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.text, "split");
        assert!(frames.pending_len() == 0, "the event was dispatched");
    }

    /// A fragment that never becomes a value poisons the response, and the terminator
    /// does not launder it (H0-A08).
    #[test]
    fn a_pending_fragment_before_the_terminator_is_a_fault() {
        let mut frames = FrameReader::with_terminator(SSE_TERMINATOR);
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        absorb_line(&mut frames, &mut accumulator, &mut sink, "data: not json");
        assert!(
            absorb_line(&mut frames, &mut accumulator, &mut sink, "data: [DONE]"),
            "the terminator still arrives"
        );
        assert!(accumulator.saw_done);
        let fault = accumulator
            .finish(&mut sink)
            .expect_err("a response with an unreadable frame is not an answer");
        assert_eq!(fault.class, ProviderErrorClass::Protocol, "{fault:?}");
        assert!(fault.message.contains("not json"), "{fault:?}");
    }

    #[test]
    fn a_text_stream_accumulates_to_the_whole_message() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        for line in [
            r#"{"choices":[{"delta":{"content":"Hel"}}]}"#,
            r#"{"choices":[{"delta":{"content":"lo"}}]}"#,
            r#"{"choices":[{"delta":{},"finish_reason":"stop"}]}"#,
            r#"{"usage":{"prompt_tokens":7,"completion_tokens":2}}"#,
        ] {
            accumulator.apply(&serde_json::from_str(line).expect("json"), &mut sink);
        }
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.text, "Hello");
        assert_eq!(outcome.finish_reason, FinishReason::Stop);
        assert_eq!(outcome.usage.input_tokens, 7);
        assert_eq!(sink.text, "Hello");
    }

    /// `finish_reason=stop` says why the model stopped; it does not say the wire
    /// finished. Only the terminator does — reading the first as the second is what
    /// let a dropped connection report a complete answer.
    #[test]
    fn a_stream_without_the_terminator_never_finishes() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        for line in [
            r#"{"choices":[{"delta":{"content":"Hel"}}]}"#,
            r#"{"choices":[{"delta":{},"finish_reason":"stop"}]}"#,
        ] {
            accumulator.apply(&serde_json::from_str(line).expect("json"), &mut sink);
        }
        let fault = accumulator
            .finish(&mut sink)
            .expect_err("a stream that never saw [DONE] is truncated");
        assert_eq!(fault.class, ProviderErrorClass::Transport, "{fault:?}");
        assert!(
            fault.message.contains("[DONE]"),
            "the refusal names the missing terminator: {fault:?}"
        );
    }

    #[test]
    fn the_done_line_is_what_marks_the_stream_finished() {
        let mut frames = FrameReader::with_terminator(SSE_TERMINATOR);
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        assert!(!accumulator.saw_done);
        assert!(absorb_line(
            &mut frames,
            &mut accumulator,
            &mut sink,
            "data: [DONE]\n"
        ));
        assert!(accumulator.saw_done);
        // A body that stops at the terminator, without its closing newline, still
        // carries a complete frame.
        let mut trailing_frames = FrameReader::with_terminator(SSE_TERMINATOR);
        let mut trailing = StreamAccumulator::default();
        assert!(absorb_line(
            &mut trailing_frames,
            &mut trailing,
            &mut sink,
            "data: [DONE]"
        ));
        assert!(trailing.saw_done);
        assert_eq!(accumulator.finish(&mut sink).expect("terminated").text, "");
    }

    #[test]
    fn unparsable_arguments_refuse_the_call_without_a_callback() {
        let mut accumulator = StreamAccumulator {
            wire_to_internal: wire_tool_names(["fs.write"].into_iter()),
            ..StreamAccumulator::default()
        };
        let mut sink = RecordingSink::default();
        for line in [
            r#"{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"fs_write","arguments":"{\"path\":"}}]}}]}"#,
            r#"{"choices":[{"delta":{},"finish_reason":"tool_calls"}]}"#,
        ] {
            accumulator.apply(&serde_json::from_str(line).expect("json"), &mut sink);
        }
        let fault = terminated(accumulator)
            .finish(&mut sink)
            .expect_err("a fragment is not an argument object");
        // Its own class, not `Protocol`: the request was fine, the model's own output was
        // not, and the loop is the layer that decides whether one bounded retry is
        // allowed (D4.5-PROTOCOL-RETRY).
        assert_eq!(
            fault.class,
            ProviderErrorClass::MalformedToolCall,
            "{fault:?}"
        );
        assert!(fault.message.contains("fs.write"), "{fault:?}");
        assert!(
            fault.message.contains("{\"path\":"),
            "the raw fragment is quoted so the failure is diagnosable: {fault:?}"
        );
        assert!(sink.tool_calls.is_empty(), "{:?}", sink.tool_calls);
    }

    #[test]
    fn a_blank_argument_payload_is_an_empty_object() {
        // Nothing was sent, so nothing was cut off: `{}` is the only reading, and it
        // is not a placeholder for text that failed to parse.
        for raw in [
            Value::Null,
            Value::String(String::new()),
            Value::String("  ".to_string()),
        ] {
            assert_eq!(
                call_arguments(raw).expect("an empty payload is an empty object"),
                serde_json::json!({})
            );
        }
    }

    #[test]
    fn tool_call_fragments_are_joined_into_one_call() {
        let mut accumulator = StreamAccumulator {
            wire_to_internal: wire_tool_names(["fs.write"].into_iter()),
            ..StreamAccumulator::default()
        };
        let mut sink = RecordingSink::default();
        for line in [
            r#"{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"fs_write","arguments":"{\"path\":"}}]}}]}"#,
            r#"{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\"C:/work/a.txt\"}"}}]}}]}"#,
            r#"{"choices":[{"delta":{},"finish_reason":"tool_calls"}]}"#,
        ] {
            accumulator.apply(&serde_json::from_str(line).expect("json"), &mut sink);
        }
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.finish_reason, FinishReason::ToolUse);
        assert_eq!(outcome.tool_calls.len(), 1);
        assert_eq!(outcome.tool_calls[0].tool_name, "fs.write");
        assert_eq!(
            outcome.tool_calls[0].arguments["path"],
            Value::String("C:/work/a.txt".to_string())
        );
        assert_eq!(sink.tool_calls.len(), 1);
    }

    #[test]
    fn reasoning_deltas_are_kept_apart_from_text() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        let chunk = serde_json::json!({
            "choices": [{"delta": {"reasoning_content": "thinking", "content": "answer"}}]
        });
        accumulator.apply(&chunk, &mut sink);
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.reasoning, "thinking");
        assert_eq!(outcome.text, "answer");
    }

    #[test]
    fn thinking_tags_in_content_are_reclassified_across_chunks() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        for text in ["<think", "ing>plan", "</think", "ing>answer"] {
            accumulator.apply(
                &serde_json::json!({
                    "choices": [{"delta": {"content": text}}]
                }),
                &mut sink,
            );
        }
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.reasoning, "plan");
        assert_eq!(outcome.text, "answer");
        assert_eq!(sink.reasoning, "plan");
        assert_eq!(sink.text, "answer");
    }

    #[test]
    fn a_gateway_thinking_prefix_without_its_angle_bracket_is_reclassified() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        accumulator.apply(
            &serde_json::json!({
                "choices": [{"delta": {"content": "<thinkingNow plan</thinking>answer"}}]
            }),
            &mut sink,
        );
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.reasoning, "Now plan");
        assert_eq!(outcome.text, "answer");
        assert_eq!(sink.reasoning, "Now plan");
        assert_eq!(sink.text, "answer");
    }

    #[test]
    fn a_gateway_thinking_prefix_allows_comparison_operators() {
        for chunks in [
            vec!["<thinkingNow compare 3 > 2</thinking>answer"],
            vec!["<thinkingNow compare 3 >", " 2</thinking>answer"],
        ] {
            let mut accumulator = StreamAccumulator::default();
            let mut sink = RecordingSink::default();
            for text in chunks {
                accumulator.apply(
                    &serde_json::json!({
                        "choices": [{"delta": {"content": text}}]
                    }),
                    &mut sink,
                );
            }
            let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
            assert_eq!(outcome.reasoning, "Now compare 3 > 2");
            assert_eq!(outcome.text, "answer");
            assert_eq!(sink.reasoning, "Now compare 3 > 2");
            assert_eq!(sink.text, "answer");
        }
    }

    #[test]
    fn a_gateway_thinking_prefix_allows_a_compact_comparison() {
        for chunks in [
            vec!["<thinkingNow(3>2)</thinking>answer"],
            vec!["<thinkingNow(3>", "2)</thinking>answer"],
        ] {
            let mut accumulator = StreamAccumulator::default();
            let mut sink = RecordingSink::default();
            for text in chunks {
                accumulator.apply(
                    &serde_json::json!({"choices": [{"delta": {"content": text}}]}),
                    &mut sink,
                );
            }
            let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
            assert_eq!(outcome.reasoning, "Now(3>2)");
            assert_eq!(outcome.text, "answer");
        }
    }

    #[test]
    fn thinking_prefixed_xml_attributes_survive_every_chunk_boundary() {
        for text in [
            "<thinkingProcess id=\"a\"><thinking>plan</thinking></thinkingProcess>",
            "<thinkingProcess ><thinking>p</thinking></thinkingProcess>",
            "<thinkingProcess id=\"a>b\"><thinking>plan</thinking></thinkingProcess>",
            "<thinkingA·B><thinking>p</thinking></thinkingA·B>",
            "<thinkingA e\u{0301}=\"1\"><thinking>p</thinking></thinkingA>",
            "<thinkingA id=\"a&amp;b\"><thinking>p</thinking></thinkingA>",
            "<thinkingA id=\"&#x41;\"><thinking>p</thinking></thinkingA>",
            "<thinkingA id=\"&#65;\"><thinking>p</thinking></thinkingA>",
        ] {
            for split in text
                .char_indices()
                .map(|(index, _)| index)
                .chain([text.len()])
            {
                let mut accumulator = StreamAccumulator::default();
                let mut sink = RecordingSink::default();
                for chunk in [&text[..split], &text[split..]] {
                    accumulator.apply(
                        &serde_json::json!({"choices": [{"delta": {"content": chunk}}]}),
                        &mut sink,
                    );
                }
                let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
                assert_eq!(outcome.reasoning, "", "{text} split at {split}");
                assert_eq!(outcome.text, text, "split at {split}");
                assert_eq!(sink.text, text, "sink split at {split}");
            }
        }
    }

    #[test]
    fn invalid_xml_attributes_fall_back_to_the_gateway_thinking_form() {
        for (text, reasoning) in [
            (
                "<thinkingNow url=\"a&b\">0</thinking>answer",
                "Now url=\"a&b\">0",
            ),
            (
                "<thinkingNow id=\"1\" id=\"2\">0</thinking>answer",
                "Now id=\"1\" id=\"2\">0",
            ),
            (
                "<thinkingNow id=\"a\u{c}b\">0</thinking>answer",
                "Now id=\"a\u{c}b\">0",
            ),
            (
                "<thinkingNow\u{c}id=\"a\">0</thinking>answer",
                "Now\u{c}id=\"a\">0",
            ),
        ] {
            let mut accumulator = StreamAccumulator::default();
            let mut sink = RecordingSink::default();
            accumulator.apply(
                &serde_json::json!({"choices": [{"delta": {"content": text}}]}),
                &mut sink,
            );
            let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
            assert_eq!(outcome.reasoning, reasoning);
            assert_eq!(outcome.text, "answer");
        }
    }

    #[test]
    fn native_reasoning_wins_a_mixed_chunk_regardless_of_tag_completion() {
        let whole = serde_json::json!({
            "choices": [{"delta": {
                "content": "<thinkingNow plan</thinking>answer",
                "reasoning_content": "native"
            }}]
        });
        let first = serde_json::json!({
            "choices": [{"delta": {
                "content": "<thinkingNow plan",
                "reasoning_content": "native"
            }}]
        });
        let second = serde_json::json!({
            "choices": [{"delta": {"content": "</thinking>answer"}}]
        });
        for chunks in [vec![whole], vec![first, second]] {
            let mut accumulator = StreamAccumulator::default();
            let mut sink = RecordingSink::default();
            for chunk in chunks {
                accumulator.apply(&chunk, &mut sink);
            }
            let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
            assert_eq!(outcome.reasoning, "native");
            assert_eq!(outcome.text, "answer");
            assert_eq!(sink.reasoning, "native");
            assert_eq!(sink.text, "answer");
        }
    }

    #[test]
    fn thinking_content_does_not_change_tool_calls() {
        let mut accumulator = StreamAccumulator {
            wire_to_internal: wire_tool_names(["fs.read"].into_iter()),
            ..StreamAccumulator::default()
        };
        let mut sink = RecordingSink::default();
        for chunk in [
            serde_json::json!({"choices": [{"delta": {"content": "<thinking>plan</thinking>"}}]}),
            serde_json::json!({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "fs_read", "arguments": "{}"}}]}}]}),
            serde_json::json!({"choices": [{"delta": {"content": "answer"}, "finish_reason": "tool_calls"}]}),
        ] {
            accumulator.apply(&chunk, &mut sink);
        }
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.reasoning, "plan");
        assert_eq!(outcome.text, "answer");
        assert_eq!(outcome.tool_calls.len(), 1);
        assert_eq!(outcome.tool_calls[0].tool_name, "fs.read");
    }

    #[test]
    fn a_literal_thinking_tag_after_the_answer_is_not_reclassified() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        accumulator.apply(
            &serde_json::json!({
                "choices": [{"delta": {"content": "answer <thinking>literal"}}]
            }),
            &mut sink,
        );
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.reasoning, "");
        assert_eq!(outcome.text, "answer <thinking>literal");
    }

    #[test]
    fn a_literal_thinking_prefixed_xml_element_is_not_lost() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        accumulator.apply(
            &serde_json::json!({
                "choices": [{"delta": {"content": "<thinkingProcess>valid</thinkingProcess>"}}]
            }),
            &mut sink,
        );
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.reasoning, "");
        assert_eq!(outcome.text, "<thinkingProcess>valid</thinkingProcess>");
    }

    #[test]
    fn tagged_and_native_reasoning_are_not_duplicated() {
        for native_first in [false, true] {
            let mut accumulator = StreamAccumulator::default();
            let mut sink = RecordingSink::default();
            let tagged = serde_json::json!({
                "choices": [{"delta": {"content": "<thinking>tagged</thinking>answer"}}]
            });
            let native = serde_json::json!({
                "choices": [{"delta": {"reasoning_content": "native"}}]
            });
            for chunk in if native_first {
                vec![native, tagged]
            } else {
                vec![tagged, native]
            } {
                accumulator.apply(&chunk, &mut sink);
            }
            let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
            let expected = if native_first { "native" } else { "tagged" };
            assert_eq!(outcome.reasoning, expected);
            assert_eq!(sink.reasoning, expected);
            assert_eq!(outcome.text, "answer");
        }
    }

    #[test]
    fn leading_whitespace_does_not_hide_a_thinking_tag() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        accumulator.apply(
            &serde_json::json!({
                "choices": [{"delta": {"content": " \n<thinking>plan</thinking>answer"}}]
            }),
            &mut sink,
        );
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.reasoning, "plan");
        assert_eq!(outcome.text, "answer");
    }

    #[test]
    fn thinking_normalization_survives_a_serde_round_trip() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        accumulator.apply(
            &serde_json::json!({
                "choices": [{"delta": {"content": "<thinking>plan"}}]
            }),
            &mut sink,
        );
        let encoded = serde_json::to_string(&accumulator).expect("encode");
        let mut restored: StreamAccumulator = serde_json::from_str(&encoded).expect("decode");
        restored.apply(
            &serde_json::json!({
                "choices": [{"delta": {"content": " more</thinking>answer"}}]
            }),
            &mut sink,
        );
        let outcome = terminated(restored).finish(&mut sink).expect("finish");
        assert_eq!(outcome.reasoning, "plan more");
        assert_eq!(outcome.text, "answer");
    }

    #[test]
    fn thinking_normalization_handles_every_utf8_boundary() {
        let text = "<thinking>思考🧠</thinking>答案";
        let boundaries = text
            .char_indices()
            .map(|(index, _)| index)
            .chain(std::iter::once(text.len()))
            .collect::<Vec<_>>();
        let byte_chunks = boundaries
            .windows(2)
            .map(|bounds| text[bounds[0]..bounds[1]].to_string())
            .collect::<Vec<_>>();
        let char_chunks = text.chars().map(|ch| ch.to_string()).collect::<Vec<_>>();
        for chunks in [char_chunks, byte_chunks] {
            let mut accumulator = StreamAccumulator::default();
            let mut sink = RecordingSink::default();
            for chunk in chunks {
                accumulator.apply(
                    &serde_json::json!({
                        "choices": [{"delta": {"content": chunk}}]
                    }),
                    &mut sink,
                );
            }
            let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
            assert_eq!(outcome.reasoning, "思考🧠");
            assert_eq!(outcome.text, "答案");
            assert_eq!(sink.reasoning, "思考🧠");
            assert_eq!(sink.text, "答案");
        }
    }

    #[test]
    fn a_pending_tag_prefix_does_not_count_as_output() {
        for text in ["<think", "<thinking", "<thinking>"] {
            let mut accumulator = StreamAccumulator::default();
            let mut sink = RecordingSink::default();
            accumulator.apply(
                &serde_json::json!({
                    "choices": [{"delta": {"content": text}}]
                }),
                &mut sink,
            );
            assert!(accumulator.before_output(), "no sink output yet: {text}");
        }
    }

    #[test]
    fn nested_xml_is_never_split_at_an_inner_thinking_close() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        accumulator.apply(&serde_json::json!({
            "choices": [{"delta": {"content": "<thinkingProcess><thinking>plan</thinking></thinkingProcess>"}}]
        }), &mut sink);
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.reasoning, "");
        assert_eq!(
            outcome.text,
            "<thinkingProcess><thinking>plan</thinking></thinkingProcess>"
        );
    }

    #[test]
    fn leading_whitespace_is_preserved_for_an_ordinary_tag() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        accumulator.apply(
            &serde_json::json!({
                "choices": [{"delta": {"content": "    <thinkingProcess>valid</thinkingProcess>"}}]
            }),
            &mut sink,
        );
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.reasoning, "");
        assert_eq!(outcome.text, "    <thinkingProcess>valid</thinkingProcess>");
    }

    #[test]
    fn an_old_snapshot_keeps_existing_text_as_the_answer_boundary() {
        let mut accumulator: StreamAccumulator = serde_json::from_value(serde_json::json!({
            "text": "answer",
            "reasoning": "",
            "toolCalls": {},
            "finishReason": null,
            "usage": {"inputTokens": 0, "outputTokens": 0},
            "sawDone": false
        }))
        .expect("old snapshot");
        let mut sink = RecordingSink::default();
        accumulator.apply(
            &serde_json::json!({
                "choices": [{"delta": {"content": "<thinking>literal</thinking>"}}]
            }),
            &mut sink,
        );
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.reasoning, "");
        assert_eq!(outcome.text, "answer<thinking>literal</thinking>");
    }

    #[test]
    fn a_server_error_before_output_stays_retry_safe() {
        let mut accumulator = StreamAccumulator::default();
        assert!(!accumulator.has_visible_output());
        accumulator.apply(
            &serde_json::json!({
                "error": {"type": "server_error", "message": "temporary"}
            }),
            &mut RecordingSink::default(),
        );
        assert!(!accumulator.has_visible_output());
        accumulator.apply(
            &serde_json::json!({
                "choices": [{"delta": {"content": "later output"}}]
            }),
            &mut RecordingSink::default(),
        );
        assert!(accumulator.has_visible_output());
    }

    #[test]
    fn an_upstream_error_before_output_is_retryable() {
        let mut accumulator = StreamAccumulator::default();
        accumulator.apply(
            &serde_json::json!({
                "error": {
                    "type": "upstream_error",
                    "message": "Response ended before completion"
                }
            }),
            &mut RecordingSink::default(),
        );
        let fault = terminated(accumulator)
            .finish(&mut RecordingSink::default())
            .expect_err("the upstream failure ends this attempt");
        assert_eq!(fault.class, ProviderErrorClass::ServerError);

        let mut used = StreamAccumulator::default();
        used.apply(
            &serde_json::json!({"choices": [{"delta": {"content": "partial"}}]}),
            &mut RecordingSink::default(),
        );
        used.apply(
            &serde_json::json!({"error": {"type": "upstream_error", "message": "cut off"}}),
            &mut RecordingSink::default(),
        );
        let fault = terminated(used)
            .finish(&mut RecordingSink::default())
            .expect_err("an answer cannot be repeated after visible output");
        assert_eq!(fault.class, ProviderErrorClass::Protocol);
    }

    /// `prompt_tokens` is the **full** input and `cached_tokens` its subset: a cache
    /// hit discounts the bill, it does not shrink the input.
    #[test]
    fn a_usage_object_keeps_the_cached_input_subset_and_the_raw_object() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        for line in [
            r#"{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}"#,
            r#"{"choices":[],"usage":{"prompt_tokens":1000,"completion_tokens":20,"total_tokens":1020,"prompt_tokens_details":{"cached_tokens":768},"completion_tokens_details":{"reasoning_tokens":8}}}"#,
        ] {
            accumulator.apply(&serde_json::from_str(line).expect("json"), &mut sink);
        }
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        let usage = &outcome.usage;
        assert_eq!(
            usage.input_tokens, 1000,
            "the full input, not the miss part"
        );
        assert_eq!(usage.output_tokens, 20);
        assert_eq!(usage.cached_input_tokens, Some(768));
        assert_eq!(usage.reasoning_tokens, Some(8));
        assert_eq!(usage.source, UsageSource::ProviderStreamFinal);
        assert_eq!(usage.hit_rate(), Some(0.768));
        assert!(usage.raw.is_some(), "the provider's own object is retained");
        assert_eq!(
            usage.raw.as_ref().expect("raw")["prompt_tokens_details"]["cached_tokens"],
            768
        );
    }

    /// The DeepSeek/Moonshot spelling: hit + miss are the two halves of the input.
    #[test]
    fn the_cache_hit_and_miss_pair_is_read_as_cached_input_over_the_whole_prompt() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        let chunk = serde_json::json!({
            "usage": {"prompt_cache_hit_tokens": 512, "prompt_cache_miss_tokens": 128, "completion_tokens": 3}
        });
        accumulator.apply(&chunk, &mut sink);
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        let usage = &outcome.usage;
        assert_eq!(usage.input_tokens, 640, "hit + miss is the full input");
        assert_eq!(usage.cached_input_tokens, Some(512));
        assert_eq!(usage.output_tokens, 3);
        assert!(usage.cache_detail_reported());
    }

    /// A stream that never carried a usage object is an **explicit absence**, not a
    /// measured zero: the loop must be able to tell the two apart.
    #[test]
    fn a_stream_without_a_usage_object_is_missing_rather_than_zero() {
        let mut accumulator = StreamAccumulator::default();
        let mut sink = RecordingSink::default();
        for line in [
            r#"{"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}"#,
            r#"{"choices":[]}"#,
        ] {
            accumulator.apply(&serde_json::from_str(line).expect("json"), &mut sink);
        }
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.usage.source, UsageSource::ProviderMissing);
        assert!(!outcome.usage.is_measured());
        assert_eq!(outcome.usage.measured_total(), None);
        assert_eq!(outcome.usage.cached_input_tokens, None);
        assert_eq!(
            outcome
                .usage
                .missing
                .as_ref()
                .map(|missing| missing.reason.as_str()),
            Some(pet_kernel::ports::USAGE_MISSING_PROVIDER_DID_NOT_REPORT)
        );
    }

    /// Without `stream_options.include_usage` a real endpoint sends no usage at all,
    /// which is how every live run ended up with an unrecorded (0-token) turn.
    #[test]
    fn the_request_asks_the_endpoint_to_report_usage_on_the_stream() {
        let provider = OpenAiCompatProvider::with_key(test_config(), "sk-test-not-a-real-key")
            .expect("provider");
        let body = request_body_for_test(&provider, &sample_request());
        assert_eq!(body["stream_options"]["include_usage"], true);
    }

    /// The declaration a test provider states, so no test relies on a default.
    fn test_limits() -> ModelLimits {
        ModelLimits::declared(131_072, 8_192).expect("test limits")
    }

    fn test_config() -> OpenAiCompatConfig {
        OpenAiCompatConfig::new("https://example.test/v1", "m1", test_limits())
    }

    #[test]
    fn the_request_body_asks_for_a_stream_and_carries_no_credentials() {
        let provider = OpenAiCompatProvider::with_key(test_config(), "sk-test-not-a-real-key")
            .expect("provider");
        let body = request_body_for_test(&provider, &sample_request());
        assert_eq!(body["stream"], true);
        assert_eq!(body["model"], "test-model");
        let text = body.to_string();
        assert!(
            !text.contains("sk-test"),
            "the key must never appear in the request body"
        );
    }

    #[test]
    fn the_request_carries_the_ceiling_it_was_given_without_a_second_one() {
        // The adapter used to clamp every request to its own 4 096, so a model
        // that declares (and can fill) a larger answer never got the chance. The
        // ceiling is computed once, from the declaration and what is left of the
        // window; the transport sends it verbatim.
        let provider = OpenAiCompatProvider::with_key(test_config(), "sk-test-not-a-real-key")
            .expect("provider");
        for asked in [256u64, 4_096, 8_192] {
            let mut request = sample_request();
            request.max_tokens = asked;
            let body = request_body_for_test(&provider, &request);
            assert_eq!(
                body["max_tokens"],
                serde_json::json!(asked),
                "a request for {asked} tokens must not be clamped"
            );
        }
        // And the declaration itself is what the provider reports.
        assert_eq!(provider.model_limits(), Some(test_limits()));
    }

    #[test]
    fn debug_output_never_contains_the_key() {
        let config = test_config();
        let text = format!("{config:?}");
        assert!(text.contains("<redacted>"), "{text}");
        assert!(text.contains("131072"), "{text}");
        assert!(!text.contains("OPENAI_API_KEY="), "{text}");
    }

    #[test]
    fn a_provider_without_a_key_does_not_exist() {
        let config = OpenAiCompatConfig {
            api_key_env: "PET_HARNESS_TEST_MISSING_KEY".to_string(),
            ..test_config()
        };
        assert!(OpenAiCompatProvider::from_env(config).is_none());
    }

    // -- the wire contract a real endpoint actually enforces -----------------

    fn tool(name: &str) -> pet_kernel::ports::ToolDeclaration {
        pet_kernel::ports::ToolDeclaration {
            name: name.to_string(),
            description: format!("{name} tool"),
            parameters: serde_json::json!({"type": "object"}),
        }
    }

    fn provider() -> OpenAiCompatProvider {
        OpenAiCompatProvider::with_key(test_config(), "sk-test-not-a-real-key").expect("provider")
    }

    fn is_openai_function_name(name: &str) -> bool {
        !name.is_empty()
            && name.chars().all(|character| {
                character.is_ascii_alphanumeric() || character == '_' || character == '-'
            })
    }

    #[test]
    fn every_tool_name_on_the_wire_is_a_legal_function_name() {
        // The contract's identifiers contain dots (`fs.read`). A strict endpoint
        // rejects the whole request over that, so the adapter owns the mapping.
        let mut request = sample_request();
        request.tools = vec![
            tool("fs.read"),
            tool("fs.write"),
            tool("fs.list"),
            tool("exec.run"),
            tool("test.sleep"),
        ];
        let body = request_body_for_test(&provider(), &request);
        let names: Vec<String> = body["tools"]
            .as_array()
            .expect("tools")
            .iter()
            .map(|entry| {
                entry["function"]["name"]
                    .as_str()
                    .expect("name")
                    .to_string()
            })
            .collect();
        assert_eq!(names.len(), 5);
        for name in &names {
            assert!(
                is_openai_function_name(name),
                "{name:?} is not a legal function name"
            );
            assert!(!name.contains('.'), "{name:?} still carries a dot");
        }
        assert_eq!(names[0], "fs_read");
    }

    #[test]
    fn tool_name_mapping_is_injective_for_a_colliding_input_set() {
        // The suffix-on-collision scheme this replaced produced `a_b` for `a.b`,
        // `a_b_2` for `a_b`, and then `a_b_2` again for the tool literally named
        // `a_b_2` — two tools behind one wire name, and the map silently kept the
        // last one. The encoding has to be injective for any input.
        let internals = ["a.b", "a_b", "a_b_2", "a.b_2", "a..b", "a_x002e", "A.b"];
        let map = wire_tool_names(internals.iter().copied());
        assert_eq!(
            map.len(),
            internals.len(),
            "one wire name per tool: {map:?}"
        );
        for internal in internals {
            let wire = wire_tool_name(internal);
            assert_eq!(
                map.get(&wire),
                Some(&internal.to_string()),
                "{internal:?} must own {wire:?}"
            );
            assert_eq!(
                internal_tool_name(&wire).as_deref(),
                Some(internal),
                "{wire:?} must decode back to {internal:?}"
            );
            assert!(
                wire.chars()
                    .all(|character| character.is_ascii_alphanumeric()
                        || character == '_'
                        || character == '-'),
                "{wire:?} is not a legal function name"
            );
        }
    }

    #[test]
    fn the_name_encoding_round_trips_every_character_it_has_to_escape() {
        for name in [
            "fs.read",
            "fs_read",
            "fs__read",
            "fs-read",
            "a.b.c",
            "a..b",
            "_",
            "__",
            ".",
            "工具.read",
            "a b",
            "a/b",
            "x%y",
        ] {
            let wire = wire_tool_name(name);
            assert_eq!(
                internal_tool_name(&wire).as_deref(),
                Some(name),
                "{name:?} -> {wire:?} must decode back"
            );
        }
    }

    #[test]
    fn a_tool_name_the_model_invented_is_never_dispatched() {
        // The model answered with `fs_delete`, which this request never declared. It must
        // reach the loop (so the refusal is visible and the model can correct itself) but
        // under a name nothing is registered as — passing the wire spelling through would
        // dispatch whatever the registry matched next, and ending the turn here cost a
        // real task 40 requests (`evidence/45/d1-coding/runs/d1c-s1`).
        let mut accumulator = StreamAccumulator {
            wire_to_internal: wire_tool_names(["fs.read"].into_iter()),
            ..StreamAccumulator::default()
        };
        let mut sink = RecordingSink::default();
        for line in [
            r#"{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"fs_delete","arguments":"{}"}}]}}]}"#,
            r#"{"choices":[{"delta":{},"finish_reason":"tool_calls"}]}"#,
        ] {
            accumulator.apply(&serde_json::from_str(line).expect("json"), &mut sink);
        }
        let outcome = terminated(accumulator)
            .finish(&mut sink)
            .expect("an invented tool name must not end the turn");
        let expected = format!("{UNDECLARED_TOOL_PREFIX}fs_delete");
        assert_eq!(
            sink.tool_calls.len(),
            1,
            "the refusal is reported, not swallowed"
        );
        assert_eq!(sink.tool_calls[0].tool_name, expected);
        assert_eq!(outcome.tool_calls[0].tool_name, expected);
        assert!(
            !expected.starts_with("fs."),
            "the name must not look like a registered tool"
        );
    }

    #[test]
    fn the_name_the_model_answers_with_is_mapped_back_to_the_internal_one() {
        let mut accumulator = StreamAccumulator {
            wire_to_internal: wire_tool_names(["fs.read"].into_iter()),
            ..StreamAccumulator::default()
        };
        let mut sink = RecordingSink::default();
        for line in [
            r#"{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"fs_read","arguments":"{\"path\":"}}]}}]}"#,
            r#"{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\"D:/w/a.txt\"}"}}]}}]}"#,
            r#"{"choices":[{"delta":{},"finish_reason":"tool_calls"}]}"#,
        ] {
            accumulator.apply(&serde_json::from_str(line).expect("json"), &mut sink);
        }
        let outcome = terminated(accumulator).finish(&mut sink).expect("finish");
        assert_eq!(outcome.tool_calls[0].tool_name, "fs.read");
        assert_eq!(outcome.tool_calls[0].arguments["path"], "D:/w/a.txt");
    }

    #[test]
    fn a_tool_round_trip_serializes_the_pairing_fields() {
        // Without these two fields a real endpoint answers 422 ("missing field
        // tool_call_id"), which is what made every second round impossible.
        let mut request = sample_request();
        request.messages = vec![
            ChatMessage::new(Role::User, "read the file"),
            ChatMessage::new(Role::Assistant, "")
                .with_tool_calls(vec![pet_kernel::ports::WireToolCall {
                    id: "operation:t1-1".to_string(),
                    name: "fs.read".to_string(),
                    arguments: "{\"path\":\"D:/w/a.txt\"}".to_string(),
                }])
                .with_reasoning("the user asked for the file, so read it"),
            ChatMessage::new(Role::Tool, "hello").answering("operation:t1-1"),
        ];
        let body = request_body_for_test(&provider(), &request);
        let messages = body["messages"].as_array().expect("messages");
        assert_eq!(messages.len(), 3);

        let assistant = &messages[1];
        assert_eq!(assistant["role"], "assistant");
        assert!(
            assistant["content"].is_null(),
            "a tool-only turn has null content"
        );
        let calls = assistant["tool_calls"].as_array().expect("tool_calls");
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0]["id"], "operation:t1-1");
        assert_eq!(calls[0]["type"], "function");
        assert_eq!(calls[0]["function"]["name"], "fs_read");
        assert_eq!(
            calls[0]["function"]["arguments"],
            "{\"path\":\"D:/w/a.txt\"}"
        );
        assert_eq!(
            assistant["reasoning_content"], "the user asked for the file, so read it",
            "a thinking model needs its own reasoning handed back with the call"
        );

        let tool_message = &messages[2];
        assert_eq!(tool_message["role"], "tool");
        assert_eq!(tool_message["tool_call_id"], "operation:t1-1");
        assert_eq!(tool_message["content"], "hello");
    }

    #[test]
    fn a_follow_up_request_repeats_reasoning_on_every_assistant_turn() {
        // The real continuation answered 400 "The reasoning_content in the
        // thinking mode must be passed back". Only the assistant turn that asked
        // for tools carried the field, so the previous hop's final answer — now
        // plain history — was missing it.
        let mut request = sample_request();
        request.messages = vec![
            ChatMessage::new(Role::System, "you are a pet"),
            ChatMessage::new(Role::User, "read the file"),
            ChatMessage::new(Role::Assistant, "")
                .with_tool_calls(vec![pet_kernel::ports::WireToolCall {
                    id: "operation:t1-1".to_string(),
                    name: "fs.read".to_string(),
                    arguments: "{\"path\":\"D:/w/a.txt\"}".to_string(),
                }])
                .with_reasoning("the user asked for the file, so read it"),
            ChatMessage::new(Role::Tool, "hello").answering("operation:t1-1"),
            ChatMessage::new(Role::Assistant, "the file says hello")
                .with_reasoning("the tool answered, so report it"),
            ChatMessage::new(Role::User, "thanks, and then?"),
        ];
        let body = request_body_for_test(&provider(), &request);
        let messages = body["messages"].as_array().expect("messages");
        assert_eq!(messages.len(), 6);
        assert_eq!(
            messages[2]["reasoning_content"], "the user asked for the file, so read it",
            "the tool-calling turn keeps its reasoning"
        );
        assert_eq!(
            messages[4]["reasoning_content"], "the tool answered, so report it",
            "the previous hop's final answer is history too, and needs its reasoning"
        );
        // …and only assistant turns carry the field.
        for index in [0, 1, 3, 5] {
            assert!(
                messages[index].get("reasoning_content").is_none(),
                "{} must not carry reasoning_content: {messages:?}",
                messages[index]["role"]
            );
        }
    }

    #[test]
    fn an_assistant_turn_that_reasoned_nothing_still_carries_the_field_empty() {
        // The field has to be present; an empty string is the honest value when
        // the model produced no reasoning, and omitting it is what the endpoint
        // rejected.
        let mut request = sample_request();
        request.messages = vec![
            ChatMessage::new(Role::User, "hi"),
            ChatMessage::new(Role::Assistant, "hello"),
            ChatMessage::new(Role::User, "again"),
        ];
        let body = request_body_for_test(&provider(), &request);
        let messages = body["messages"].as_array().expect("messages");
        assert_eq!(
            messages[1]["reasoning_content"],
            Value::String(String::new()),
            "present and empty, not absent and not null: {messages:?}"
        );
    }

    /// H0-A13: the three branches of "do not think", each on a real body.
    ///
    /// A downgrade is only a downgrade if the endpoint can read it. The dialect is
    /// declared on the config — never inferred from a model name — and the third branch
    /// is the honest one: no field, no claim.
    #[test]
    fn the_downgrade_is_spelled_in_the_dialect_the_endpoint_reads() {
        let mut request = sample_request();
        request.reasoning_enabled = false;

        for (dialect, field, expected) in [
            (
                ReasoningDialect::OpenAiEffort,
                "reasoning_effort",
                serde_json::json!("none"),
            ),
            (
                ReasoningDialect::ThinkingType,
                "thinking",
                serde_json::json!({"type": "disabled"}),
            ),
        ] {
            let mut config = test_config();
            config.reasoning_dialect = dialect;
            let provider =
                OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
            let body = request_body_for_test(&provider, &request);
            assert_eq!(
                body[field], expected,
                "{dialect:?} has to write its own close field: {body:?}"
            );
            assert!(
                body.get("reasoning").is_none(),
                "{dialect:?} must not also leave the old placeholder: {body:?}"
            );
        }

        // No declared spelling: nothing is written, and the provider says so instead of
        // pretending. This is the branch that used to be an empty `reasoning` object.
        let mut config = test_config();
        config.reasoning_dialect = ReasoningDialect::Unsupported;
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let body = request_body_for_test(&provider, &request);
        for field in [
            "reasoning",
            "reasoning_effort",
            "thinking",
            "enable_thinking",
        ] {
            assert!(
                body.get(field).is_none(),
                "an unsupported dialect writes no placeholder; {field:?} is present: {body:?}"
            );
        }
        assert_eq!(
            provider.reasoning_downgrade_support(),
            pet_kernel::ports::CapabilityState::Unsupported,
            "the loop has to be able to tell 'asked and could not' from 'asked and did'"
        );
    }

    #[test]
    fn the_official_deepseek_host_selects_the_thinking_type_dialect() {
        for (base_url, expected) in [
            ("https://api.deepseek.com", ReasoningDialect::ThinkingType),
            (
                "https://api.deepseek.com/v1",
                ReasoningDialect::ThinkingType,
            ),
            (
                "https://API.DEEPSEEK.COM/v1",
                ReasoningDialect::ThinkingType,
            ),
            (
                "https://api.deepseek.com:443/v1",
                ReasoningDialect::ThinkingType,
            ),
            ("https://api.openai.com/v1", ReasoningDialect::OpenAiEffort),
            ("https://custom.example/v1", ReasoningDialect::OpenAiEffort),
            ("http://127.0.0.1:8080/v1", ReasoningDialect::OpenAiEffort),
            (
                "https://api.deepseek.com.evil.example/v1",
                ReasoningDialect::OpenAiEffort,
            ),
            (
                "https://evil.example/api.deepseek.com/v1",
                ReasoningDialect::OpenAiEffort,
            ),
            (
                "https://api.deepseek.com@evil.example/v1",
                ReasoningDialect::OpenAiEffort,
            ),
            (
                "https://evil-api.deepseek.com/v1",
                ReasoningDialect::OpenAiEffort,
            ),
            ("api.deepseek.com", ReasoningDialect::OpenAiEffort),
        ] {
            let config = OpenAiCompatConfig::new(base_url, "m1", test_limits());
            assert_eq!(
                config.reasoning_dialect, expected,
                "{base_url} must select {expected:?}"
            );
        }
    }

    #[test]
    fn a_deepseek_downgrade_writes_thinking_disabled_and_other_hosts_keep_their_dialect() {
        let mut request = sample_request();
        request.reasoning_enabled = false;

        let config = OpenAiCompatConfig::new(
            "https://api.deepseek.com/v1",
            "deepseek-chat",
            test_limits(),
        );
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let body = request_body_for_test(&provider, &request);
        assert_eq!(
            body["thinking"],
            serde_json::json!({"type": "disabled"}),
            "a DeepSeek length recovery must turn thinking off in its own dialect: {body:?}"
        );
        assert!(body.get("reasoning_effort").is_none(), "{body:?}");

        for base_url in [
            "https://api.openai.com/v1",
            "https://custom.example/v1",
            "https://api.deepseek.com.evil.example/v1",
        ] {
            let config = OpenAiCompatConfig::new(base_url, "m1", test_limits());
            let provider =
                OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
            let body = request_body_for_test(&provider, &request);
            assert_eq!(
                body["reasoning_effort"],
                serde_json::json!("none"),
                "{base_url} keeps the OpenAI effort dialect: {body:?}"
            );
            assert!(body.get("thinking").is_none(), "{base_url}: {body:?}");
        }
    }

    /// The positive control for the paragraph above: a dialect that can spell the
    /// downgrade says so, and the request that *wants* thinking is left alone.
    #[test]
    fn a_request_that_wants_thinking_carries_no_close_field() {
        let request = sample_request();
        let body = request_body_for_test(&provider(), &request);
        for field in ["reasoning_effort", "thinking", "reasoning"] {
            assert!(
                body.get(field).is_none(),
                "nothing asked for a downgrade, so {field:?} must not appear: {body:?}"
            );
        }
    }

    /// 声明了档位之后，每一档写的是**它自己的**字面量。
    ///
    /// 这一条钉的是 wire 契约：产品与上层按 `low`/`medium`/`high` 说话，线上必须就是这三个
    /// 词，不能有大小写、别名或第二个拼法。
    #[test]
    fn every_declared_level_reaches_the_wire_with_its_own_literal() {
        for (effort, expected) in [
            (ReasoningEffort::Low, "low"),
            (ReasoningEffort::Medium, "medium"),
            (ReasoningEffort::High, "high"),
        ] {
            let config = test_config()
                .with_reasoning_effort(effort)
                .with_reasoning_efforts(ReasoningEfforts::ALL);
            let provider =
                OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
            let body = request_body_for_test(&provider, &sample_request());
            assert_eq!(
                body["reasoning_effort"],
                serde_json::json!(expected),
                "档位 {expected} 必须原样到线上: {body:?}"
            );
            assert!(
                body.get("thinking").is_none(),
                "档位走 `reasoning_effort`，不该多写一个 `thinking`: {body:?}"
            );
        }
    }

    /// `none` 仍然是 `"none"`，而且不需要模型声明过它。
    ///
    /// 与降级路径同一个字面量：线上关于“关思考”只有一种事实，无论这句话来自这一轮的降级
    /// 还是来自配置里选的那一档。
    #[test]
    fn an_explicit_none_is_still_the_none_literal() {
        let config = test_config().with_reasoning_effort(ReasoningEffort::None);
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let body = request_body_for_test(&provider, &sample_request());
        assert_eq!(
            body["reasoning_effort"],
            serde_json::json!("none"),
            "关思考是任何模型都读得懂的一句，不需要先声明档位"
        );

        // 同一个字面量也能说给只有开关的方言：`--reasoning-effort none` 在 DeepSeek 那种
        // 方言上写成 `thinking: {"type": "disabled"}`，而不是什么都不发。
        let mut config = test_config().with_reasoning_effort(ReasoningEffort::None);
        config.reasoning_dialect = ReasoningDialect::ThinkingType;
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let body = request_body_for_test(&provider, &sample_request());
        assert_eq!(
            body["thinking"],
            serde_json::json!({"type": "disabled"}),
            "{body:?}"
        );
        assert!(body.get("reasoning_effort").is_none(), "{body:?}");
    }

    /// 模型没声明的档位一个字节都不写 —— 这是这一批唯一会换来上游 4xx 的错误。
    #[test]
    fn a_level_the_model_has_not_declared_is_never_sent() {
        // 一个都没声明：默认状态，也是所有既有部署的状态。
        let config = test_config().with_reasoning_effort(ReasoningEffort::High);
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let body = request_body_for_test(&provider, &sample_request());
        assert!(
            body.get("reasoning_effort").is_none(),
            "没声明的模型不能凭空带上档位: {body:?}"
        );

        // 声明了 low，请求的是 high：没声明的**那一档**不发，不是整份声明作废。
        let config = test_config()
            .with_reasoning_effort(ReasoningEffort::High)
            .with_reasoning_efforts(ReasoningEfforts {
                low: true,
                ..ReasoningEfforts::NONE
            });
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let body = request_body_for_test(&provider, &sample_request());
        assert!(
            body.get("reasoning_effort").is_none(),
            "high 没被声明过，就不能写: {body:?}"
        );

        // 同一份声明下，声明过的那一档照发。
        let config = test_config()
            .with_reasoning_effort(ReasoningEffort::Low)
            .with_reasoning_efforts(ReasoningEfforts {
                low: true,
                ..ReasoningEfforts::NONE
            });
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let body = request_body_for_test(&provider, &sample_request());
        assert_eq!(
            body["reasoning_effort"],
            serde_json::json!("low"),
            "{body:?}"
        );
    }

    /// 不表态：即使声明了档位，请求也与这一批之前逐字节相同。
    #[test]
    fn an_unspecified_effort_writes_nothing_even_when_levels_are_declared() {
        let config = test_config().with_reasoning_efforts(ReasoningEfforts::ALL);
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let body = request_body_for_test(&provider, &sample_request());
        for field in ["reasoning_effort", "thinking", "reasoning"] {
            assert!(
                body.get(field).is_none(),
                "没选档位就不写 {field:?}: {body:?}"
            );
        }
    }

    /// 这一轮被降级时，配置里选的档位必须让位：一次长度恢复请求正是为了不再思考才发的。
    #[test]
    fn a_downgraded_request_never_carries_the_configured_level() {
        let config = test_config()
            .with_reasoning_effort(ReasoningEffort::High)
            .with_reasoning_efforts(ReasoningEfforts::ALL);
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let mut request = sample_request();
        request.reasoning_enabled = false;
        let body = request_body_for_test(&provider, &request);
        assert_eq!(
            body["reasoning_effort"],
            serde_json::json!("none"),
            "降级胜过配置里的 high: {body:?}"
        );
    }

    /// DeepSeek 风格方言（官方 `api.deepseek.com`）：关思考仍是 `thinking.type = disabled`，
    /// 声明过的档位写成 `thinking.type = enabled` + `reasoning_effort`。
    ///
    /// The provider's own `/models` listing declares `effort.supported_levels`
    /// (`["low","high","max"]` for DeepSeek V4) and its classic chat path sends both fields;
    /// treating this dialect as "on/off only" silently dropped every level on the official
    /// endpoint. A level the model did not declare is still never sent.
    #[test]
    fn the_deepseek_dialect_carries_a_declared_level_and_none_stays_disabled() {
        let mut config = test_config()
            .with_reasoning_effort(ReasoningEffort::Medium)
            .with_reasoning_efforts(ReasoningEfforts::ALL);
        config.reasoning_dialect = ReasoningDialect::ThinkingType;
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let body = request_body_for_test(&provider, &sample_request());
        assert_eq!(
            body["reasoning_effort"],
            serde_json::json!("medium"),
            "{body:?}"
        );
        assert_eq!(
            body["thinking"],
            serde_json::json!({"type": "enabled"}),
            "{body:?}"
        );

        // 未声明的档位在这个方言上也不发，连 thinking: enabled 都不写。
        let mut config = test_config()
            .with_reasoning_effort(ReasoningEffort::Max)
            .with_reasoning_efforts(ReasoningEfforts {
                low: true,
                high: true,
                ..ReasoningEfforts::NONE
            });
        config.reasoning_dialect = ReasoningDialect::ThinkingType;
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let body = request_body_for_test(&provider, &sample_request());
        for field in ["reasoning_effort", "thinking", "reasoning"] {
            assert!(
                body.get(field).is_none(),
                "max 未声明就不写 {field:?}: {body:?}"
            );
        }
    }

    /// 没有任何可写字段的方言不会因为一个档位就编出一个字段。
    #[test]
    fn a_dialect_without_levels_writes_no_level() {
        let mut config = test_config()
            .with_reasoning_effort(ReasoningEffort::Medium)
            .with_reasoning_efforts(ReasoningEfforts::ALL);
        config.reasoning_dialect = ReasoningDialect::Unsupported;
        let provider =
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
        let body = request_body_for_test(&provider, &sample_request());
        for field in ["reasoning_effort", "thinking", "reasoning"] {
            assert!(
                body.get(field).is_none(),
                "Unsupported 没有档位可写，{field:?} 不该出现: {body:?}"
            );
        }
    }

    /// 供应商声明的档位名都认（含 DeepSeek 的 `max` 与 OpenAI 的 `minimal`/`xhigh`）；
    /// 打错的一个词是“没有这个档位”，不是“不表态”。
    #[test]
    fn a_level_is_only_its_own_word() {
        for (text, expected) in [
            ("none", ReasoningEffort::None),
            ("minimal", ReasoningEffort::Minimal),
            ("low", ReasoningEffort::Low),
            ("Medium", ReasoningEffort::Medium),
            (" high ", ReasoningEffort::High),
            ("xhigh", ReasoningEffort::XHigh),
            ("max", ReasoningEffort::Max),
        ] {
            assert_eq!(ReasoningEffort::parse(text), Some(expected), "{text:?}");
        }
        for text in ["", "hgih", "ultra", "0"] {
            assert_eq!(
                ReasoningEffort::parse(text),
                None,
                "{text:?} 不是供应商认的档位，不能读成不表态"
            );
        }
        // 供应商声明里的每个档位名都能原样走到线上。
        for (effort, expected) in [
            (ReasoningEffort::Minimal, "minimal"),
            (ReasoningEffort::XHigh, "xhigh"),
            (ReasoningEffort::Max, "max"),
        ] {
            let config = test_config()
                .with_reasoning_effort(effort)
                .with_reasoning_efforts(ReasoningEfforts::ALL);
            let provider =
                OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
            let body = request_body_for_test(&provider, &sample_request());
            assert_eq!(
                body["reasoning_effort"],
                serde_json::json!(expected),
                "{body:?}"
            );
        }
    }

    #[test]
    fn a_downgraded_request_still_replays_the_reasoning_it_was_given() {
        // The real 400 (D4.5 §A4/A5, `evidence/45/c4-a3/runs/a3-marker`): the length
        // recovery request asks for no *new* thinking, and a previous version stripped
        // `reasoning_content` from the history along with it. The endpoint answered `The
        // reasoning_content in the thinking mode must be passed back` — the history is a
        // fact of the past, and turning thinking off for one request does not unsay it.
        //
        // H0-A13: the "no new thinking" half is now the dialect's own field
        // (`reasoning_effort: none` here) instead of the empty `reasoning` object this
        // test used to assert. That object was the defect: the endpoint had no way to
        // read it, so the downgrade it claimed never happened.
        let mut request = sample_request();
        request.reasoning_enabled = false;
        request.messages = vec![
            ChatMessage::new(Role::System, "you are a pet"),
            ChatMessage::new(Role::User, "read the file"),
            ChatMessage::new(Role::Assistant, "")
                .with_tool_calls(vec![pet_kernel::ports::WireToolCall {
                    id: "operation:t1-1".to_string(),
                    name: "fs.read".to_string(),
                    arguments: "{\"path\":\"D:/w/a.txt\"}".to_string(),
                }])
                .with_reasoning("kept from a thinking hop"),
            ChatMessage::new(Role::Tool, "hello").answering("operation:t1-1"),
            ChatMessage::new(Role::Assistant, "done").with_reasoning("also kept"),
            // An assistant turn that reasoned nothing says nothing: no empty string is
            // invented for a request that is not asking for thinking.
            ChatMessage::new(Role::Assistant, "a plain reply"),
        ];
        let body = request_body_for_test(&provider(), &request);
        assert_eq!(
            body["reasoning_effort"],
            serde_json::json!("none"),
            "the request says it wants no new thinking in the field the endpoint reads"
        );
        assert!(
            body.get("reasoning").is_none(),
            "the empty `reasoning` object is gone: it was never a downgrade: {body:?}"
        );
        let messages = body["messages"].as_array().expect("messages");
        assert_eq!(
            messages[2]["reasoning_content"], "kept from a thinking hop",
            "the tool-calling turn keeps the reasoning the model gave it"
        );
        assert_eq!(
            messages[4]["reasoning_content"], "also kept",
            "the previous hop's answer keeps its reasoning too"
        );
        assert!(
            messages[5].get("reasoning_content").is_none(),
            "an assistant turn with no reasoning carries no field on a downgraded \
             request: {messages:?}"
        );
        // The tool pairing is unaffected by the downgrade.
        assert_eq!(messages[2]["tool_calls"][0]["id"], "operation:t1-1");
        assert_eq!(messages[3]["tool_call_id"], "operation:t1-1");
    }

    /// Several tool rounds in one history, which is the shape the real run reached before
    /// the endpoint refused it: every assistant turn that asked for a call carries its
    /// own reasoning, and so does the hop that finally answered.
    #[test]
    fn a_multi_round_tool_conversation_replays_every_rounds_reasoning() {
        let mut request = sample_request();
        request.messages = vec![
            ChatMessage::new(Role::User, "do three things"),
            ChatMessage::new(Role::Assistant, "")
                .with_tool_calls(vec![pet_kernel::ports::WireToolCall {
                    id: "operation:t1-1".to_string(),
                    name: "exec.run".to_string(),
                    arguments: "{\"program\":\"cmd\"}".to_string(),
                }])
                .with_reasoning("round one: run the first command"),
            ChatMessage::new(Role::Tool, "one").answering("operation:t1-1"),
            ChatMessage::new(Role::Assistant, "")
                .with_tool_calls(vec![pet_kernel::ports::WireToolCall {
                    id: "operation:t1-2".to_string(),
                    name: "exec.run".to_string(),
                    arguments: "{\"program\":\"cmd\"}".to_string(),
                }])
                .with_reasoning("round two: the first answered, run the second"),
            ChatMessage::new(Role::Tool, "two").answering("operation:t1-2"),
            ChatMessage::new(Role::Assistant, "")
                .with_tool_calls(vec![pet_kernel::ports::WireToolCall {
                    id: "operation:t1-3".to_string(),
                    name: "exec.run".to_string(),
                    arguments: "{\"program\":\"cmd\"}".to_string(),
                }])
                .with_reasoning("round three: one more, then report"),
            ChatMessage::new(Role::Tool, "three").answering("operation:t1-3"),
            ChatMessage::new(Role::Assistant, "all three ran").with_reasoning("reporting"),
        ];
        for reasoning_enabled in [true, false] {
            let mut request = request.clone();
            request.reasoning_enabled = reasoning_enabled;
            let body = request_body_for_test(&provider(), &request);
            let messages = body["messages"].as_array().expect("messages").clone();
            let assistants: Vec<&Value> = messages
                .iter()
                .filter(|message| message["role"] == "assistant")
                .collect();
            assert_eq!(assistants.len(), 4, "three rounds and the answer");
            for (index, assistant) in assistants.iter().enumerate() {
                assert!(
                    assistant
                        .get("reasoning_content")
                        .and_then(|value| value.as_str())
                        .is_some(),
                    "assistant turn {index} lost its reasoning with reasoning_enabled=\
                     {reasoning_enabled}: {assistant:?}"
                );
            }
            assert_eq!(
                assistants[0]["reasoning_content"],
                "round one: run the first command"
            );
            assert_eq!(assistants[3]["reasoning_content"], "reporting");
        }
    }

    /// After a fold the history begins with the summary, and the turns behind the cut are
    /// gone. The ones still sent keep their reasoning — a compaction that dropped it
    /// would put the endpoint back in the state that answered 400.
    #[test]
    fn a_folded_history_replays_the_reasoning_of_the_turns_it_kept() {
        // What `CompactionPlan::summary_message` produces: a system turn, so nothing that
        // reads the request can mistake it for reasoning the model gave.
        let summary = ChatMessage::new(
            Role::System,
            "[earlier context, summarised] two turns were folded",
        );
        let mut request = sample_request();
        request.messages = vec![
            summary,
            ChatMessage::new(Role::Assistant, "")
                .with_tool_calls(vec![pet_kernel::ports::WireToolCall {
                    id: "operation:t1-3".to_string(),
                    name: "fs.write".to_string(),
                    arguments: "{\"path\":\"D:/w/a.txt\"}".to_string(),
                }])
                .with_reasoning("after the fold, still mine"),
            ChatMessage::new(Role::Tool, "written").answering("operation:t1-3"),
            ChatMessage::new(Role::Assistant, "done").with_reasoning("and so is this"),
        ];
        let body = request_body_for_test(&provider(), &request);
        let messages = body["messages"].as_array().expect("messages");
        assert_eq!(
            messages[0]["role"], "system",
            "the summary is not a model turn"
        );
        assert!(
            messages[0].get("reasoning_content").is_none(),
            "a summary is not reasoning the model produced: {messages:?}"
        );
        assert_eq!(
            messages[1]["reasoning_content"],
            "after the fold, still mine"
        );
        assert_eq!(messages[3]["reasoning_content"], "and so is this");
    }

    #[test]
    fn a_failure_keeps_the_endpoint_sentence_and_drops_credentials() {
        let body = r#"{"error":{"message":"The supported API model names are a, b, but you \
passed test-model. authorization: Bearer sk-abcdefghijklmnop"}}"#;
        let message = provider_failure_message(400, body, "sk-abcdefghijklmnop");
        assert!(message.contains("HTTP 400"), "{message}");
        assert!(message.contains("supported API model names"), "{message}");
        assert!(!message.contains("sk-abcdefghij"), "{message}");
        assert!(!message.to_lowercase().contains("bearer sk-"), "{message}");
    }

    #[test]
    fn redaction_leaves_ordinary_text_alone() {
        let text = "a short message about tasks and skills";
        assert_eq!(redact_secrets(text, "unused"), text);
    }

    #[test]
    fn redaction_catches_short_keys_and_leaves_words_containing_sk_alone() {
        // A short key is still a key: the previous threshold of 8 characters let
        // `sk-ab` through.
        assert_eq!(redact_secrets("key=sk-ab", "unused"), "key=sk-<redacted>");
        assert_eq!(
            redact_secrets("Authorization: Bearer sk-x", "unused"),
            "Authorization: Bearer <redacted>"
        );
        // Prose that merely contains the letters is not a credential.
        for text in [
            "desk-job and task-sketch are words",
            "risk-assessment",
            "the sk- prefix marks a secret",
        ] {
            let redacted = redact_secrets(text, "unused");
            assert!(
                redacted.contains("desk-job")
                    || redacted.contains("risk-assessment")
                    || redacted.contains("sk- prefix"),
                "{text:?} was over-redacted: {redacted:?}"
            );
            assert!(!redacted.contains("<redacted>"), "{text:?} -> {redacted:?}");
        }
    }

    #[test]
    fn the_configured_key_is_removed_even_when_it_does_not_look_like_one() {
        let key = "plain-value-with-no-prefix";
        let redacted = redact_secrets(&format!("upstream said: {key} is wrong"), key);
        assert!(!redacted.contains(key), "{redacted}");
        assert!(redacted.contains("<redacted-key>"), "{redacted}");
    }

    #[test]
    fn every_provider_error_leaves_through_the_redacting_constructor() {
        // Structural guard: the adapter has exactly one `ProviderError::new`, and
        // it is the one that redacts. A new error exit added with `::new` directly
        // would make this fail, which is the point — the exits are otherwise easy
        // to miss when a new branch is added.
        let source = include_str!("openai.rs");
        let production = match source.find("#[cfg(test)]") {
            Some(at) => &source[..at],
            None => source,
        };
        let constructions = production
            .lines()
            .filter(|line| !line.trim_start().starts_with("//"))
            .filter(|line| line.contains("ProviderError::new("))
            .count();
        assert_eq!(
            constructions, 1,
            "expected exactly one ProviderError::new( in the adapter (the redacting `failed`), 
             found {constructions}"
        );
        // Every text-bearing exit is a redacting one. Two families count, and only these
        // two: this file's own `failed`/`failed_at` (which end in the constructor above),
        // and the exits the *call* owns rather than the protocol — `crate::transport`'s
        // `failed_at`/`deadline_error`/`exchange`, which have their own redaction test
        // (`transport::tests::the_shared_exits_redact_the_text_they_are_handed`). The floor
        // is the same as before the attempt loop moved there: the point is that a *new*
        // exit cannot appear without being one of these.
        let own = production.matches("self.failed(").count()
            + production.matches("self.failed_at(").count()
            + production.matches("self.refuse(").count();
        let shared = production.matches("crate::transport::").count();
        let failed_calls = own + shared;
        assert!(
            failed_calls >= 5,
            "every exit should go through a redacting constructor: only {failed_calls} call sites"
        );
        // …and `failed` is only worth having if it actually redacts.
        assert!(
            production.contains("redact_secrets(&text.into(), &self.api_key)"),
            "the single error constructor must redact"
        );
    }
}
