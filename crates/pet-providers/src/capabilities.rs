//! Where a model's capability facts come from, and what an undeclared one means.
//!
//! Three declaration sources, the same precedence as the limits
//! ([`crate::limits`]): the command line, the product's model config, then the provider's
//! own listing. Each of the three tri-state facts is resolved **on its own** — a model whose
//! product entry declares `image_input` but says nothing about `thinking` has one declared
//! fact and one undeclared one, and the undeclared one stays [`CapabilityState::Unknown`].
//!
//! `reasoningEfforts` rides the same three sources and the same precedence, but it is not a
//! tri-state fact and not a fourth slot in [`pet_kernel::ports::ModelCapabilities`]: it names
//! *which* levels of thinking the model accepts (`low`/`medium`/`high`), so it is a set, and it
//! is read by the adapters that can spell a level. Undeclared means the empty set — no level is
//! ever written, because an undeclared level is an upstream 4xx rather than a deeper thought.
//!
//! The one thing this module must not do is make "undeclared" mean "unsupported" for
//! everything. Existing deployments have no capability stanza at all; refusing their
//! images costs them nothing (they were never sent), but refusing their *tools* would break
//! every text model this harness already runs. The policy therefore lives in the consumer,
//! per capability, and is stated where it is applied
//! ([`pet_kernel::ports::ModelCapabilities::tools_allowed`]).
//!
//! Upstream reference: `kimi-code-latest`
//! `packages/agent-core-v2/src/llm-adapter/contract/capability.ts:3-40` (the shape and the
//! unknown sentinel) and `crates/dim-agent-types/src/model.rs:62-102` (a catalog value with
//! `Option`al limits, converted to an exact one only once a source declares). MIT.

use pet_kernel::ports::{CapabilityState, ModelCapabilities, ModelLimits};
use serde_json::Value;

use crate::openai::ReasoningEfforts;

/// What one source says about each capability, if anything.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct DeclaredCapabilities {
    pub image_input: Option<CapabilityState>,
    pub tool_calling: Option<CapabilityState>,
    pub thinking: Option<CapabilityState>,
    /// 这个模型声明接受哪些思考档位（`reasoningEfforts`）。
    ///
    /// 与 `thinking` 分开的一个事实：`thinking: true` 只说“这个模型会思考”，不说它认
    /// `low`/`medium`/`high` 里的哪一个。只认 `none` 的兼容网关会把 `high` 当 400 拒掉，
    /// 所以档位必须有自己的一份声明，缺了就一个都不发。
    pub reasoning_efforts: Option<ReasoningEfforts>,
}

impl DeclaredCapabilities {
    pub fn is_empty(&self) -> bool {
        self.image_input.is_none()
            && self.tool_calling.is_none()
            && self.thinking.is_none()
            && self.reasoning_efforts.is_none()
    }

    /// `other` wins wherever it says something; `self` fills the gaps.
    fn merged_over(self, other: DeclaredCapabilities) -> DeclaredCapabilities {
        DeclaredCapabilities {
            image_input: other.image_input.or(self.image_input),
            tool_calling: other.tool_calling.or(self.tool_calling),
            thinking: other.thinking.or(self.thinking),
            reasoning_efforts: other.reasoning_efforts.or(self.reasoning_efforts),
        }
    }

    /// Reads an operator's declaration: `--capabilities '{"imageInput": true}'`.
    ///
    /// Strict on purpose. Every key must be one this build knows and every value must be a
    /// state it can act on, because a declaration that is silently half-understood is a
    /// declaration the operator believes and the harness does not.
    pub fn from_declaration_json(text: &str) -> Result<DeclaredCapabilities, String> {
        let value: Value =
            serde_json::from_str(text).map_err(|error| format!("is not valid JSON: {error}"))?;
        let object = value.as_object().ok_or_else(|| {
            "must be a JSON object of capability declarations, for example \
             {\"imageInput\": true, \"toolCalling\": \"unsupported\", \"thinking\": true}"
                .to_string()
        })?;
        let mut declared = DeclaredCapabilities::default();
        for (key, raw) in object {
            // 档位不是三态能力，所以它在三个槽之外单独读：值是一份取值清单，不是一个
            // supported/unsupported。
            if is_efforts_key(key) {
                declared.reasoning_efforts =
                    Some(parse_efforts(raw).map_err(|error| format!("{key} {error}"))?);
                continue;
            }
            let slot = match canonical_key(key) {
                Some(slot) => slot,
                None => {
                    return Err(format!(
                        "names {key:?}, which is not a capability this build knows; the ones it \
                         knows are imageInput (vision), toolCalling, thinking and \
                         reasoningEfforts (none/minimal/low/medium/high/xhigh/max)"
                    ))
                }
            };
            let state = parse_state(raw).map_err(|error| format!("{key} {error}"))?;
            *slot_of(&mut declared, slot) = Some(state);
        }
        Ok(declared)
    }

    /// Reads a model entry of the product config, or one entry of a `GET /models` listing.
    ///
    /// Lenient in the other direction: a descriptor carries many fields this build does not
    /// use (audio, video, pricing, cache hints), and refusing somebody else's listing for
    /// having extra facts would make discovery useless. Unknown keys are ignored; known keys
    /// with unreadable values are treated as "not declared" rather than guessed.
    pub fn from_descriptor(declaration: &Value) -> DeclaredCapabilities {
        let Some(object) = declaration.as_object() else {
            return DeclaredCapabilities::default();
        };
        let mut declared = DeclaredCapabilities::default();
        let nested = object.get("capabilities").and_then(Value::as_object);
        let read = |slot: CapabilitySlot, raw: Option<&Value>, declared: &mut Self| {
            if let Some(state) = raw.and_then(|value| parse_state(value).ok()) {
                *slot_of(declared, slot) = Some(state);
            }
        };
        for (key, raw) in object {
            if key == "capabilities" || key == "modalities" {
                continue;
            }
            if is_efforts_key(key) {
                if let Ok(efforts) = parse_efforts(raw) {
                    declared.reasoning_efforts = Some(efforts);
                }
                continue;
            }
            if let Some(efforts) = provider_efforts(key, raw) {
                declared.reasoning_efforts = Some(efforts);
                continue;
            }
            if let Some(slot) = canonical_key(key) {
                read(slot, Some(raw), &mut declared);
            }
        }
        if let Some(nested) = nested {
            for (key, raw) in nested {
                if key == "modalities" {
                    continue;
                }
                if is_efforts_key(key) {
                    if let Ok(efforts) = parse_efforts(raw) {
                        declared.reasoning_efforts = Some(efforts);
                    }
                    continue;
                }
                if let Some(efforts) = provider_efforts(key, raw) {
                    declared.reasoning_efforts = Some(efforts);
                    continue;
                }
                if let Some(slot) = canonical_key(key) {
                    read(slot, Some(raw), &mut declared);
                }
            }
        }
        // `modalities: ["text", "image"]` is a declaration of what the model accepts.
        if declared.image_input.is_none() {
            if let Some(modalities) = object.get("modalities").and_then(Value::as_array) {
                let names: Vec<String> = modalities
                    .iter()
                    .filter_map(Value::as_str)
                    .map(|name| name.to_ascii_lowercase())
                    .collect();
                if !names.is_empty() {
                    let images = names
                        .iter()
                        .any(|name| name == "image" || name == "images" || name == "vision");
                    declared.image_input = Some(if images {
                        CapabilityState::Supported
                    } else {
                        CapabilityState::Unsupported
                    });
                }
            }
        }
        declared
    }
}

/// The three slots, so one loop can address any of them.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum CapabilitySlot {
    ImageInput,
    ToolCalling,
    Thinking,
}

fn slot_of(
    declared: &mut DeclaredCapabilities,
    slot: CapabilitySlot,
) -> &mut Option<CapabilityState> {
    match slot {
        CapabilitySlot::ImageInput => &mut declared.image_input,
        CapabilitySlot::ToolCalling => &mut declared.tool_calling,
        CapabilitySlot::Thinking => &mut declared.thinking,
    }
}

/// The keys an operator or a listing may use, folded to the slot they name.
fn canonical_key(key: &str) -> Option<CapabilitySlot> {
    match fold_key(key).as_str() {
        "imageinput" | "imagein" | "vision" | "visioninput" | "images" => {
            Some(CapabilitySlot::ImageInput)
        }
        "toolcalling" | "toolcall" | "tooluse" | "tools" | "tooluseinput" => {
            Some(CapabilitySlot::ToolCalling)
        }
        "thinking" | "reasoning" | "reasoningcontent" => Some(CapabilitySlot::Thinking),
        // Facts this build does not act on (audio, video, structured output, …) are
        // neither a slot nor an error: a descriptor is allowed to know more than we do.
        _ => None,
    }
}

/// 键名的折叠：去掉非字母数字并对齐小写，`reasoningEfforts` 与 `reasoning_efforts` 同一个键。
fn fold_key(key: &str) -> String {
    key.chars()
        .filter(|character| character.is_ascii_alphanumeric())
        .map(|character| character.to_ascii_lowercase())
        .collect()
}

/// 档位声明的键名。**不是**三态能力，所以它有自己的键，而不是挤进 [`canonical_key`]。
fn is_efforts_key(key: &str) -> bool {
    matches!(
        fold_key(key).as_str(),
        "reasoningefforts" | "reasoninglevels"
    )
}

/// Reads the effort declaration out of a provider's own listing entry.
///
/// Two shapes are in the wild:
/// * the official DeepSeek `/models` entry: `"effort": {"supported_levels": ["low","high","max"],
///   "default_level": "high"}`;
/// * the models.dev record: `"reasoning_options": [{"type": "toggle"}, {"type": "effort",
///   "values": ["low","high","max"]}]`.
///
/// Only the level list is read here; the default level is the product's default-choice matter
/// and the launch intent (`--reasoning-effort`) is always explicit. `None` means the key is not
/// this shape at all (a descriptor is allowed to carry unrelated fields); a malformed level list
/// is treated exactly like an unknown key in [`DeclaredCapabilities::from_descriptor`] — not
/// declared, never a guess.
fn provider_efforts(key: &str, raw: &Value) -> Option<ReasoningEfforts> {
    match fold_key(key).as_str() {
        "effort" => {
            let levels = raw
                .as_object()
                .and_then(|object| object.get("supported_levels"))
                .or_else(|| raw.as_object().and_then(|object| object.get("levels")))?;
            parse_efforts(levels).ok()
        }
        "reasoningoptions" => {
            let items = raw.as_array()?;
            let mut found: Option<ReasoningEfforts> = None;
            for item in items {
                let Some(object) = item.as_object() else {
                    continue;
                };
                let kind = object.get("type").and_then(Value::as_str).unwrap_or("");
                if !kind.eq_ignore_ascii_case("effort") {
                    continue;
                }
                let Some(values) = object.get("values") else {
                    continue;
                };
                if let Ok(efforts) = parse_efforts(values) {
                    found = Some(efforts);
                }
            }
            found
        }
        _ => None,
    }
}

/// 一份档位声明：`["low", "high"]` 或 `"low,high"`。
///
/// 严格：这份声明是“写不写 `reasoning_effort`”的唯一依据，一份读不懂的声明如果被当成
/// 空声明，操作者会以为自己开了档位而线上什么都没变（或反过来，凭空写一个上游不认的
/// 取值换来 4xx）。
fn parse_efforts(raw: &Value) -> Result<ReasoningEfforts, String> {
    match raw {
        Value::Array(items) => {
            let mut names = Vec::with_capacity(items.len());
            for item in items {
                let name = item.as_str().ok_or_else(|| {
                    format!(
                        "is {item}, which is not a reasoning level name; use \
                         [\"low\", \"medium\", \"high\", \"max\"]"
                    )
                })?;
                names.push(name);
            }
            ReasoningEfforts::parse_names(names)
        }
        Value::String(text) => ReasoningEfforts::parse_names(text.split(',')),
        other => Err(format!(
            "is {other}, which is not a list of reasoning levels; use \
             [\"low\", \"medium\", \"high\", \"max\"] or \"low,medium,high\""
        )),
    }
}

fn parse_state(raw: &Value) -> Result<CapabilityState, String> {
    match raw {
        Value::Bool(true) => Ok(CapabilityState::Supported),
        Value::Bool(false) => Ok(CapabilityState::Unsupported),
        Value::Null => Ok(CapabilityState::Unknown),
        Value::String(text) => CapabilityState::parse(text).ok_or_else(|| {
            format!(
                "is {text:?}, which is not a capability state; use true/false or \
                 \"supported\"/\"unsupported\"/\"unknown\""
            )
        }),
        other => Err(format!(
            "is {other}, which is not a capability state; use true/false or \
             \"supported\"/\"unsupported\"/\"unknown\""
        )),
    }
}

/// Which source declared a capability.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CapabilitySource {
    CommandLine,
    ProductModelConfig,
    ProviderMetadata,
}

impl CapabilitySource {
    pub fn name(self) -> &'static str {
        match self {
            CapabilitySource::CommandLine => "--capabilities",
            CapabilitySource::ProductModelConfig => "the product model config",
            CapabilitySource::ProviderMetadata => "provider model metadata",
        }
    }
}

/// The resolved facts plus where each one came from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ResolvedCapabilities {
    pub capabilities: ModelCapabilities,
    /// 这个模型声明接受的思考档位（三个来源按同一优先级合并）。空集合 = 没人为它声明过。
    pub reasoning_efforts: ReasoningEfforts,
    pub image_input: Option<CapabilitySource>,
    pub tool_calling: Option<CapabilitySource>,
    pub thinking: Option<CapabilitySource>,
    pub reasoning_efforts_source: Option<CapabilitySource>,
}

impl ResolvedCapabilities {
    /// The capabilities this run uses.
    pub fn capabilities(&self) -> ModelCapabilities {
        self.capabilities
    }

    /// The operator's line for a declared fact, when there is one to show.
    pub fn diagnostics(&self) -> Vec<String> {
        [
            ("imageInput", self.image_input),
            ("toolCalling", self.tool_calling),
            ("thinking", self.thinking),
            ("reasoningEfforts", self.reasoning_efforts_source),
        ]
        .into_iter()
        .filter_map(|(name, source)| {
            source.map(|source| format!("{name} declared by {}", source.name()))
        })
        .collect()
    }
}

/// Every declared capability has exactly one origin chosen the documented way.
///
/// `limits` is already resolved; this value reports the same window, so a capabilities
/// object and a context budget can never disagree about how much room there is.
pub fn resolve(
    limits: ModelLimits,
    command_line: DeclaredCapabilities,
    product: DeclaredCapabilities,
    provider: DeclaredCapabilities,
) -> ResolvedCapabilities {
    // Lowest precedence first: each `merged_over` lets its argument win where it speaks.
    let merged = provider.merged_over(product).merged_over(command_line);
    ResolvedCapabilities {
        capabilities: ModelCapabilities::declared(
            limits,
            merged.image_input.unwrap_or(CapabilityState::Unknown),
            merged.tool_calling.unwrap_or(CapabilityState::Unknown),
            merged.thinking.unwrap_or(CapabilityState::Unknown),
        ),
        reasoning_efforts: merged.reasoning_efforts.unwrap_or_default(),
        image_input: origin(
            command_line.image_input,
            product.image_input,
            provider.image_input,
        ),
        tool_calling: origin(
            command_line.tool_calling,
            product.tool_calling,
            provider.tool_calling,
        ),
        thinking: origin(command_line.thinking, product.thinking, provider.thinking),
        reasoning_efforts_source: origin(
            command_line.reasoning_efforts,
            product.reasoning_efforts,
            provider.reasoning_efforts,
        ),
    }
}

/// Which source spoke about one fact: the first in the documented order.
///
/// Read from the *declaration slots*, not from the merged value, so the diagnostic
/// describes the precedence that produced the value instead of re-deriving it.
fn origin<T>(
    command_line: Option<T>,
    product: Option<T>,
    provider: Option<T>,
) -> Option<CapabilitySource> {
    if command_line.is_some() {
        return Some(CapabilitySource::CommandLine);
    }
    if product.is_some() {
        return Some(CapabilitySource::ProductModelConfig);
    }
    if provider.is_some() {
        return Some(CapabilitySource::ProviderMetadata);
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    fn limits() -> ModelLimits {
        ModelLimits::declared(32_768, 4_096).expect("declaration")
    }

    #[test]
    fn nothing_declared_is_every_capability_unknown_and_never_supported() {
        let resolved = resolve(
            limits(),
            DeclaredCapabilities::default(),
            DeclaredCapabilities::default(),
            DeclaredCapabilities::default(),
        );
        assert_eq!(resolved.capabilities.image_input, CapabilityState::Unknown);
        assert_eq!(resolved.capabilities.tool_calling, CapabilityState::Unknown);
        assert_eq!(resolved.capabilities.thinking, CapabilityState::Unknown);
        assert!(
            !resolved.capabilities.image_input_allowed(),
            "unknown is not a yes for images"
        );
        assert!(
            resolved.capabilities.tools_allowed(),
            "unknown must not withhold tools from every existing text model"
        );
        assert!(resolved.capabilities.reasoning_allowed());
        assert_eq!(
            resolved.capabilities.undeclared(),
            vec!["image_input", "tool_calling", "thinking"]
        );
        assert!(resolved.diagnostics().is_empty());
    }

    #[test]
    fn the_three_sources_resolve_in_the_documented_order_per_fact() {
        let resolved = resolve(
            limits(),
            DeclaredCapabilities {
                image_input: Some(CapabilityState::Unsupported),
                ..DeclaredCapabilities::default()
            },
            DeclaredCapabilities {
                image_input: Some(CapabilityState::Supported),
                tool_calling: Some(CapabilityState::Supported),
                ..DeclaredCapabilities::default()
            },
            DeclaredCapabilities {
                image_input: Some(CapabilityState::Supported),
                tool_calling: Some(CapabilityState::Unsupported),
                thinking: Some(CapabilityState::Supported),
                ..DeclaredCapabilities::default()
            },
        );
        assert_eq!(
            resolved.capabilities.image_input,
            CapabilityState::Unsupported,
            "the command line wins"
        );
        assert_eq!(resolved.image_input, Some(CapabilitySource::CommandLine));
        assert_eq!(
            resolved.capabilities.tool_calling,
            CapabilityState::Supported,
            "the product config beats the provider listing"
        );
        assert_eq!(
            resolved.tool_calling,
            Some(CapabilitySource::ProductModelConfig)
        );
        assert_eq!(
            resolved.capabilities.thinking,
            CapabilityState::Supported,
            "a fact only the provider declares is still used"
        );
        assert_eq!(resolved.thinking, Some(CapabilitySource::ProviderMetadata));
    }

    #[test]
    fn the_window_is_the_resolved_declaration_and_not_a_second_number() {
        let resolved = resolve(
            limits(),
            DeclaredCapabilities::default(),
            DeclaredCapabilities::default(),
            DeclaredCapabilities::default(),
        );
        assert_eq!(resolved.capabilities.context_window, 32_768);
        assert_eq!(resolved.capabilities.max_output_tokens, 4_096);
    }

    #[test]
    fn an_operator_declaration_reads_every_documented_spelling_and_refuses_the_rest() {
        let declared = DeclaredCapabilities::from_declaration_json(
            r#"{"imageInput": true, "tool_calling": "unsupported", "reasoning": "unknown"}"#,
        )
        .expect("declaration parses");
        assert_eq!(declared.image_input, Some(CapabilityState::Supported));
        assert_eq!(declared.tool_calling, Some(CapabilityState::Unsupported));
        assert_eq!(declared.thinking, Some(CapabilityState::Unknown));
        for text in [
            r#"{"visions": true}"#,
            r#"{"imageInput": "maybe"}"#,
            r#"{"imageInput": 1}"#,
            r#"["image"]"#,
            "not json",
        ] {
            let error = DeclaredCapabilities::from_declaration_json(text)
                .expect_err(&format!("{text} must be refused"));
            assert!(!error.is_empty(), "{text}");
        }
        // The refusal names what the operator can actually write.
        let error = DeclaredCapabilities::from_declaration_json(r#"{"visions": true}"#)
            .expect_err("unknown key");
        assert!(error.contains("imageInput"), "{error}");
    }

    #[test]
    fn a_descriptor_is_read_leniently_and_never_guessed() {
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "capabilities": {"image_input": true, "audio_in": true, "pricing": {}},
            "context_length": 131072,
        }));
        assert_eq!(declared.image_input, Some(CapabilityState::Supported));
        assert_eq!(
            declared.tool_calling, None,
            "a descriptor that says nothing about tools has not declared them"
        );
        // `modalities` is a declaration of what is accepted.
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "modalities": ["text"],
        }));
        assert_eq!(declared.image_input, Some(CapabilityState::Unsupported));
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "modalities": ["text", "image"],
        }));
        assert_eq!(declared.image_input, Some(CapabilityState::Supported));
        // A flat boolean is the other spelling in the wild.
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "vision": true, "tool_calling": false, "thinking": true,
        }));
        assert_eq!(declared.image_input, Some(CapabilityState::Supported));
        assert_eq!(declared.tool_calling, Some(CapabilityState::Unsupported));
        assert_eq!(declared.thinking, Some(CapabilityState::Supported));
        // An unreadable value is "not declared", never a guess.
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "vision": "perhaps",
        }));
        assert_eq!(declared.image_input, None);
    }

    #[test]
    fn a_reasoning_levels_declaration_is_read_from_the_same_json_and_stays_strict() {
        // 两种写法都认：数组（产品按模型声明的那一份）与逗号串（命令行上手写的）。
        for text in [
            r#"{"reasoningEfforts": ["low", "high"]}"#,
            r#"{"reasoningEfforts": "low,high"}"#,
            r#"{"reasoning_efforts": ["high", "low"]}"#,
        ] {
            let declared =
                DeclaredCapabilities::from_declaration_json(text).expect("declaration parses");
            assert_eq!(
                declared.reasoning_efforts,
                Some(ReasoningEfforts {
                    low: true,
                    high: true,
                    ..ReasoningEfforts::NONE
                }),
                "{text}"
            );
        }
        // `none` 是一个已知但不需要声明的名字：接受并忽略，它由方言表达。
        let declared =
            DeclaredCapabilities::from_declaration_json(r#"{"reasoningEfforts": "none"}"#)
                .expect("`none` is a known name");
        assert_eq!(declared.reasoning_efforts, Some(ReasoningEfforts::NONE));
        // 不认识的档位名与认不出的形状都是错：一份被默默半读懂的声明，
        // 是操作者以为自己声明了、harness 却没当回事的那种声明。
        for text in [
            r#"{"reasoningEfforts": ["ultra"]}"#,
            r#"{"reasoningEfforts": 3}"#,
            r#"{"reasoningEfforts": true}"#,
        ] {
            let error = DeclaredCapabilities::from_declaration_json(text)
                .expect_err(&format!("{text} must be refused"));
            assert!(error.contains("reasoning level"), "{text}: {error}");
        }
        // 描述符路径仍然宽容：读不懂就当没声明，不因此让别人的 listing 不可用。
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "reasoningEfforts": ["low"],
        }));
        assert_eq!(
            declared.reasoning_efforts.map(|efforts| efforts.low),
            Some(true)
        );
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "capabilities": {"reasoningEfforts": ["medium", "high"]},
        }));
        assert_eq!(
            declared.reasoning_efforts,
            Some(ReasoningEfforts {
                medium: true,
                high: true,
                ..ReasoningEfforts::NONE
            }),
            "嵌套在 capabilities 里的那一份也算"
        );
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "reasoningEfforts": "banana",
        }));
        assert_eq!(declared.reasoning_efforts, None);
    }

    #[test]
    fn a_providers_own_listing_shapes_declare_levels_including_max_and_xhigh() {
        // DeepSeek 官方 /models：{"effort": {"supported_levels": ["low","high","max"], ...}}
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"},
        }));
        assert_eq!(
            declared.reasoning_efforts,
            Some(ReasoningEfforts {
                low: true,
                high: true,
                max: true,
                ..ReasoningEfforts::NONE
            })
        );
        // models.dev 的 reasoning_options（toggle 项不算档位）。
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "reasoning_options": [
                {"type": "toggle"},
                {"type": "effort", "values": ["minimal", "low", "high", "xhigh"]},
            ],
        }));
        assert_eq!(
            declared.reasoning_efforts,
            Some(ReasoningEfforts {
                minimal: true,
                low: true,
                high: true,
                xhigh: true,
                ..ReasoningEfforts::NONE
            })
        );
        // 写坏了的档位名 = 没声明（描述符路径宽容），绝不按名字猜。
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "effort": {"supported_levels": ["ultra"]},
        }));
        assert_eq!(declared.reasoning_efforts, None);
        // 没有 effort 项（只有 toggle）的 reasoning_options 不编档位。
        let declared = DeclaredCapabilities::from_descriptor(&serde_json::json!({
            "reasoning_options": [{"type": "toggle"}],
        }));
        assert_eq!(declared.reasoning_efforts, None);
        // 命令行声明里的新名字同样合法。
        let declared =
            DeclaredCapabilities::from_declaration_json(r#"{"reasoningEfforts": ["low", "max"]}"#)
                .expect("max is a provider-declared level");
        assert_eq!(
            declared.reasoning_efforts,
            Some(ReasoningEfforts {
                low: true,
                max: true,
                ..ReasoningEfforts::NONE
            })
        );
    }

    #[test]
    fn the_declared_levels_resolve_by_the_same_precedence_as_the_other_facts() {
        let levels = |low: bool, medium: bool, high: bool| ReasoningEfforts {
            low,
            medium,
            high,
            ..ReasoningEfforts::NONE
        };
        let resolved = resolve(
            limits(),
            DeclaredCapabilities::default(),
            DeclaredCapabilities {
                reasoning_efforts: Some(levels(true, true, true)),
                ..DeclaredCapabilities::default()
            },
            DeclaredCapabilities {
                reasoning_efforts: Some(levels(true, false, false)),
                ..DeclaredCapabilities::default()
            },
        );
        assert_eq!(
            resolved.reasoning_efforts,
            levels(true, true, true),
            "the product config beats the provider listing"
        );
        assert_eq!(
            resolved.reasoning_efforts_source,
            Some(CapabilitySource::ProductModelConfig)
        );
        assert!(
            resolved
                .diagnostics()
                .iter()
                .any(|line| line.starts_with("reasoningEfforts declared by")),
            "{:?}",
            resolved.diagnostics()
        );
        // 三个来源都没说话时是空集合，不是“全接受”。
        let resolved = resolve(
            limits(),
            DeclaredCapabilities::default(),
            DeclaredCapabilities::default(),
            DeclaredCapabilities::default(),
        );
        assert!(resolved.reasoning_efforts.is_empty());
        assert_eq!(resolved.reasoning_efforts_source, None);
    }
}
