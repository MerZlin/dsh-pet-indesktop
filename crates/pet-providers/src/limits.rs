//! Where a model's window facts come from: three declaration sources, one
//! precedence, and a refusal when none of them declares.
//!
//! A model's `contextWindow` and `maxOutputTokens` are facts about the model, not
//! settings with sensible defaults. The order below is the whole contract:
//!
//! 1. **An explicit CLI override** (`--context-window`, `--max-output-tokens`) —
//!    the operator said so, in this invocation, about this model;
//! 2. **The product's model config** (`--model-config <file>`) — the product
//!    ships a declaration for the model it selected;
//! 3. **Provider model metadata discovery** (`GET {base}/models`, see
//!    [`crate::OpenAiCompatProvider::discover_limits`], or the scripted
//!    provider's own declaration) — what the endpoint says about itself.
//!
//! The **window** decides whether a model can be started at all: it is a fact about the
//! model, nothing in this module invents one, and no caller may build a request from a
//! guessed one. The **output ceiling** is not in that class — it is derived, from whatever
//! states one when a source does and from the window when none does
//! ([`derived_output`]), and every resolution says which of the two happened
//! ([`OutputResolution`]). A user is therefore never asked to supply the ceiling, and a
//! source is free to state only the window it knows.
//!
//! A model no source gives a window for is refused by [`resolve`] with
//! [`UndeclaredLimits`], whose message names the sources that were tried and how to state
//! the one fact that is missing.
//!
//! The descriptor projection is a source-level port of Dim's catalog reader
//! (`crates/dim-app-server/src/model_catalog.rs`, `declared_limit_values` /
//! `declared_limits`), MIT, Copyright (c) 2026 arcships; see `NOTICE`.
//!
//! Which *listed entry* a configured id is, is a separate question, answered by
//! the same file's `match_models` through [`crate::matching`]. Discovery
//! ([`resolve_model_metadata`]) asks it, then reads the limits from the entry it
//! identified — never from a neighbouring one.

use crate::matching::{match_model_id, MatchKind, UnmatchedModelId};
use pet_kernel::ports::ModelLimits;
use serde_json::Value;

/// Which source declared the limits the run is using.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LimitSource {
    /// `--context-window` / `--max-output-tokens`.
    CommandLine,
    /// The product's model config file.
    ProductModelConfig,
    /// The provider's own declaration or its `models` listing.
    ProviderMetadata,
    /// A frozen execution snapshot: what this child really ran as when it was spawned (F3 resume).
    ExecutionSnapshot,
}

impl LimitSource {
    pub fn name(self) -> &'static str {
        match self {
            LimitSource::CommandLine => "--context-window/--max-output-tokens",
            LimitSource::ProductModelConfig => "the product model config",
            LimitSource::ProviderMetadata => "provider model metadata",
            LimitSource::ExecutionSnapshot => "the execution snapshot",
        }
    }
}

/// How the output ceiling of a resolution was arrived at.
///
/// The distinction is the whole of Task A's output half: a ceiling a source stated is a **model
/// fact**, and a ceiling derived from the window is a **budget this build chose**. They are never
/// mixed into one number a reader cannot tell apart, and the derived one is recorded as derived
/// wherever the limits are written down (an execution snapshot, a turn's facts).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OutputResolution {
    /// A source stated it; the source is named.
    Declared(LimitSource),
    /// No source stated it, so it is [`derived_output`] of the window.
    DerivedFromWindow,
}

impl OutputResolution {
    /// Whether the ceiling is this build's own conservative choice rather than a stated fact.
    pub fn is_derived(self) -> bool {
        matches!(self, OutputResolution::DerivedFromWindow)
    }
}

/// A resolved declaration plus where it came from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ResolvedLimits {
    pub limits: ModelLimits,
    /// The source that declared the **window** — the fact that made the model startable.
    pub source: LimitSource,
    /// Where the output ceiling came from (stated, or derived from the window).
    pub output: OutputResolution,
}

/// What each source declared — **partially**: a source that knows the window and not the
/// ceiling states exactly that, and [`resolve`] derives the rest.
///
/// `product` and `provider` are already per-model lookups; the caller does the
/// lookup and passes the answer, so this module stays free of I/O.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Declarations {
    pub command_line: DeclaredLimits,
    pub product: DeclaredLimits,
    pub provider: DeclaredLimits,
}

impl Declarations {
    /// The sources in precedence order, the list [`resolve`] walks.
    fn sources(&self) -> [(LimitSource, DeclaredLimits); 3] {
        [
            (LimitSource::CommandLine, self.command_line),
            (LimitSource::ProductModelConfig, self.product),
            (LimitSource::ProviderMetadata, self.provider),
        ]
    }
}

/// No usable limits for the model: no window anywhere, or a declaration that contradicts itself.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UndeclaredLimits {
    pub model_id: String,
    /// Which limit strings the message must name, in a stable order. Empty when the declaration
    /// was present but unusable (see `reason`).
    pub missing: Vec<&'static str>,
    /// The specific reason the declaration cannot be used, when it is not a plain absence.
    pub reason: Option<String>,
}

impl std::fmt::Display for UndeclaredLimits {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if let Some(reason) = &self.reason {
            return write!(
                formatter,
                "the limits of model {:?} are not usable: {reason}",
                self.model_id
            );
        }
        write!(
            formatter,
            "the context window of model {:?} is not declared ({}). A window is a fact about the \
             model, not a default, so this run is refused instead of guessing one — the output \
             ceiling, unlike the window, is derived automatically and is not something to \
             supply. State the window with `--context-window <tokens>`, add the model to the \
             product model config passed with `--model-config <file>` ({{\"models\": \
             {{\"<id>\": {{\"contextWindow\": N}}}}}}), let the endpoint's GET /models state it, \
             or let the product's model directory identify the model",
            self.model_id,
            self.missing.join(" and ")
        )
    }
}

impl std::error::Error for UndeclaredLimits {}

/// The output ceiling this build derives when no source states one: a share of the window,
/// so that one answer plus its tool calls fit without any global fixed cap truncating a long
/// output. A declared `maxOutputTokens` is always respected as-is; when none is declared, the
/// answer ceiling is `window / DERIVED_OUTPUT_DIVISOR`, clamped only into `1..=window`.
///
/// A caller that wants a different ceiling states it; nothing else may.
pub const DERIVED_OUTPUT_DIVISOR: u64 = 4;

/// The derived output ceiling for `window`.
pub fn derived_output(window: u64) -> u64 {
    (window / DERIVED_OUTPUT_DIVISOR).clamp(1, window.max(1))
}

/// The resolution: the window from the first source that states one, the ceiling from the first
/// source that states one, and the derived ceiling when none does.
///
/// The two facts are taken **independently** on purpose. A role whose connection document states
/// the window while the product config states the ceiling is a real shape; refusing it because no
/// single source stated both was the defect this replaces. What is still refused is a model no
/// source gives a window for (there is nothing to derive from) and a declaration that contradicts
/// itself (an answer larger than the window it fits in).
pub fn resolve(
    model_id: &str,
    declarations: Declarations,
) -> Result<ResolvedLimits, UndeclaredLimits> {
    let sources = declarations.sources();
    let declared_window = sources
        .iter()
        .find_map(|(source, declared)| declared.context_window.map(|window| (*source, window)))
        .filter(|(_, window)| *window > 0);
    declared_window
        .ok_or_else(|| UndeclaredLimits {
            model_id: model_id.to_string(),
            missing: vec!["contextWindow"],
            reason: None,
        })
        .and_then(|(source, window)| {
            let stated = sources.iter().find_map(|(source, declared)| {
                declared.max_output_tokens.map(|output| (*source, output))
            });
            let (output, resolution) = match stated {
                Some((output_source, output)) if output <= window => {
                    (output, OutputResolution::Declared(output_source))
                }
                Some((_, output)) => {
                    return Err(UndeclaredLimits {
                        model_id: model_id.to_string(),
                        missing: Vec::new(),
                        reason: Some(format!(
                            "the declaration contradicts itself: maxOutputTokens ({output}) is \
                             larger than the context window ({window}), and one answer is part of \
                             the same window"
                        )),
                    })
                }
                None => (derived_output(window), OutputResolution::DerivedFromWindow),
            };
            ModelLimits::declared(window, output)
                .map(|limits| ResolvedLimits {
                    limits,
                    source,
                    output: resolution,
                })
                .map_err(|reason| UndeclaredLimits {
                    model_id: model_id.to_string(),
                    missing: Vec::new(),
                    reason: Some(reason),
                })
        })
}

/// The product's model config: the declarations the product ships for the models
/// it can select.
///
/// The file is the product's own spelling of the model facts, one entry per model
/// id:
///
/// ```json
/// {"models": {"deepseek-v4": {"contextWindow": 131072, "maxOutputTokens": 8192}}}
/// ```
///
/// An entry states what it knows: one limit or two. An entry with a window and no
/// ceiling declares the window, and [`resolve`] derives the ceiling from it — what
/// this contract forbids is inventing the **window**, not completing a ceiling.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct ProductModelConfig {
    entries: Vec<(String, Value)>,
}

impl ProductModelConfig {
    pub fn from_json(text: &str) -> Result<ProductModelConfig, String> {
        let value: Value =
            serde_json::from_str(text).map_err(|error| format!("is not valid JSON: {error}"))?;
        let models = value
            .get("models")
            .and_then(Value::as_object)
            .ok_or_else(|| {
                "must be an object with a \"models\" object of per-model declarations".to_string()
            })?;
        let entries = models
            .iter()
            .map(|(id, declaration)| (id.clone(), declaration.clone()))
            .collect();
        Ok(ProductModelConfig { entries })
    }

    /// What `model_id`'s entry declares — partially. An entry that states only the window
    /// declares only the window; deriving the rest is [`resolve`]'s job, not this one's.
    pub fn declaration(&self, model_id: &str) -> DeclaredLimits {
        let Some((_, declaration)) = self.entries.iter().find(|(id, _)| id == model_id) else {
            return DeclaredLimits::default();
        };
        let (context_window, max_output_tokens) = declared_limits(declaration);
        DeclaredLimits {
            context_window,
            max_output_tokens,
        }
    }

    /// The capability declarations of `model_id`'s entry, when it has any.
    ///
    /// Read from the same entry the limits come from, and only from it: a capability
    /// stanza on a neighbouring model is not this model's fact. An entry with no
    /// `capabilities` block (every config written before this field existed) declares
    /// nothing, and "nothing" stays unknown.
    pub fn capability_declaration(
        &self,
        model_id: &str,
    ) -> crate::capabilities::DeclaredCapabilities {
        let Some((_, declaration)) = self.entries.iter().find(|(id, _)| id == model_id) else {
            return crate::capabilities::DeclaredCapabilities::default();
        };
        crate::capabilities::DeclaredCapabilities::from_descriptor(declaration)
    }
}

/// The limits a descriptor declares, in any of the spellings the ecosystem uses.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct DeclaredLimits {
    pub context_window: Option<u64>,
    pub max_output_tokens: Option<u64>,
}

impl From<ModelLimits> for DeclaredLimits {
    fn from(limits: ModelLimits) -> DeclaredLimits {
        DeclaredLimits {
            context_window: Some(limits.context_window),
            max_output_tokens: Some(limits.max_output_tokens),
        }
    }
}

impl DeclaredLimits {
    /// Whether this declaration states nothing at all.
    pub fn is_empty(&self) -> bool {
        self.context_window.is_none() && self.max_output_tokens.is_none()
    }

    /// This declaration as usable limits, when it states a window: the ceiling is the stated one
    /// or [`derived_output`] of the window. The caller learns which, so nothing downstream has to
    /// guess whether a number was a fact or this build's choice.
    pub fn resolved(&self, source: LimitSource) -> Option<ResolvedLimits> {
        let window = self.context_window.filter(|window| *window > 0)?;
        let output = match self.max_output_tokens.filter(|output| *output > 0) {
            Some(output) if output <= window => (output, OutputResolution::Declared(source)),
            Some(_) => (derived_output(window), OutputResolution::DerivedFromWindow),
            None => (derived_output(window), OutputResolution::DerivedFromWindow),
        };
        ModelLimits::declared(window, output.0)
            .ok()
            .map(|limits| ResolvedLimits {
                limits,
                source,
                output: output.1,
            })
    }
}

fn positive(value: Option<&Value>) -> Option<u64> {
    let number = value?.as_u64()?;
    (number > 0).then_some(number)
}

/// The values that declare a model's two limits, in the order the projection
/// reads them (ported from Dim's `declared_limit_values`).
///
/// Besides the descriptor keys this reads the flat keys other listings use —
/// OpenRouter's `context_length` and `top_provider.max_completion_tokens`,
/// vLLM's `max_model_len`, LM Studio's `max_context_length` — so one projection
/// serves the product config, the `models` listing and a stored record alike.
pub fn declared_limits(declaration: &Value) -> (Option<u64>, Option<u64>) {
    let Some(object) = declaration.as_object() else {
        return (None, None);
    };
    let mut context: Vec<&Value> = Vec::new();
    for key in [
        "contextWindow",
        "context_window",
        "contextLength",
        "context_length",
        "inputTokenLimit",
        "max_model_len",
        "max_context_length",
    ] {
        if let Some(value) = object.get(key) {
            context.push(value);
        }
    }
    for (outer, inner) in [
        ("limit", "context"),
        ("capabilities", "contextWindow"),
        ("limits", "contextWindow"),
    ] {
        if let Some(value) = object.get(outer).and_then(|value| value.get(inner)) {
            context.push(value);
        }
    }
    let mut output: Vec<&Value> = Vec::new();
    for key in ["maxOutputTokens", "max_output_tokens", "outputTokenLimit"] {
        if let Some(value) = object.get(key) {
            output.push(value);
        }
    }
    for (outer, inner) in [
        ("limit", "output"),
        ("capabilities", "maxOutputTokens"),
        ("limits", "maxOutputTokens"),
        ("top_provider", "max_completion_tokens"),
    ] {
        if let Some(value) = object.get(outer).and_then(|value| value.get(inner)) {
            output.push(value);
        }
    }
    (
        context.into_iter().find_map(|value| positive(Some(value))),
        output.into_iter().find_map(|value| positive(Some(value))),
    )
}

/// The listed entry a configured model id was identified as, and its declaration.
#[derive(Clone, Debug, PartialEq)]
pub struct ModelMetadata {
    /// The id the caller configured, in the product's own spelling.
    pub configured_id: String,
    /// The id the endpoint lists — the entry the limits are read from.
    pub provider_id: String,
    pub matched: MatchKind,
    /// What the identified entry declares, **partially**: a listing that states only the window
    /// declares only the window. Neither field is filled in from a neighbour.
    pub declared: DeclaredLimits,
    /// What the identified entry declares about capabilities (usually nothing).
    pub capabilities: crate::capabilities::DeclaredCapabilities,
}

/// What a `GET /models` body says about the configured model id.
#[derive(Clone, Debug, PartialEq)]
pub enum ModelListing {
    /// One listed entry was identified as the configured model.
    Identified(ModelMetadata),
    /// No listed entry was identified; the payload carries what was on offer.
    Unlisted(UnmatchedModelId),
}

impl ModelListing {
    /// What the identified entry declares, partially.
    pub fn declared(&self) -> DeclaredLimits {
        match self {
            ModelListing::Identified(metadata) => metadata.declared,
            ModelListing::Unlisted(_) => DeclaredLimits::default(),
        }
    }

    /// The identified entry's usable limits, when it states a window: the ceiling is the stated
    /// one or [`derived_output`] of the window. A convenience over [`ModelListing::declared`] for
    /// a caller that is not composing several sources.
    pub fn limits(&self) -> Option<ModelLimits> {
        self.declared()
            .resolved(LimitSource::ProviderMetadata)
            .map(|resolved| resolved.limits)
    }

    /// What the identified entry declares about capabilities.
    ///
    /// A listing that identified nothing declares nothing: capabilities are read from the
    /// entry the model *is*, never from a neighbour that happened to look similar.
    pub fn capabilities(&self) -> crate::capabilities::DeclaredCapabilities {
        match self {
            ModelListing::Identified(metadata) => metadata.capabilities,
            ModelListing::Unlisted(_) => crate::capabilities::DeclaredCapabilities::default(),
        }
    }

    /// The line discovery shows the operator: the configured id, the entry it
    /// became, and — when nothing was adopted — every id the endpoint does list
    /// and why none of them was a match.
    ///
    /// `None` only when the listing spells the configured id itself *and* states both numbers:
    /// there is no mapping, and nothing missing, to report.
    pub fn diagnostic(&self) -> Option<String> {
        let metadata = match self {
            ModelListing::Unlisted(unmatched) => return Some(unmatched.to_string()),
            ModelListing::Identified(metadata) => metadata,
        };
        let declared = metadata.declared;
        match (declared.context_window, metadata.matched) {
            (Some(window), MatchKind::Exact) if declared.max_output_tokens.is_some() => {
                let _ = window;
                None
            }
            (Some(window), matched) => Some(format!(
                "model {:?} → the endpoint's entry {:?} ({}), contextWindow {} maxOutputTokens {}",
                metadata.configured_id,
                metadata.provider_id,
                matched,
                window,
                declared
                    .max_output_tokens
                    .map(|output| output.to_string())
                    .unwrap_or_else(|| "derived from the window".to_string())
            )),
            (None, matched) => Some(format!(
                "model {:?} → the endpoint's entry {:?} ({}), which declares no usable window",
                metadata.configured_id, metadata.provider_id, matched
            )),
        }
    }
}

/// The ids this product shipped as its own default and the endpoint lists under
/// another id: `(the former id, the id the endpoint lists)`.
///
/// One entry, because only a fact this product can vouch for belongs here: a real
/// `POST /chat/completions` that named `deepseek-v4-flash` answered
/// `model: "deepseek-flash"`, and the same endpoint's `GET /models` lists
/// `deepseek-flash` — the same model under the endpoint's own name. Resemblance
/// is *not* evidence (see [`crate::matching`]); a rename is, and it is written
/// down here once instead of being inferred.
const PRODUCT_RENAMED_DEFAULTS: &[(&str, &str)] = &[("deepseek-v4-flash", "deepseek-flash")];

/// The listed id that `model_id` was renamed to, when `model_id` is a former
/// default of this product.
///
/// The comparison is the literal id, not a fuzzy one: a rename is exactly one id
/// becoming another, and a caller who spells it some third way is refused rather
/// than aliased by resemblance.
fn compatibility_alias(model_id: &str) -> Option<&'static str> {
    PRODUCT_RENAMED_DEFAULTS
        .iter()
        .find(|(former, _)| *former == model_id)
        .map(|(_, listed)| *listed)
}

/// Projects an OpenAI-compatible `GET /models` body onto the model id the caller
/// configured.
///
/// Two shapes are accepted because both are in the wild: the listings wrapper
/// (`{"data": [{"id": …}, …]}`) and a bare descriptor object. A listed entry is
/// identified through [`crate::matching::match_model_id`] — exact spelling, then
/// one spelling variant, then one near miss that clears both of Dim's thresholds
/// — and the limits are read from *that* entry. A listing that does not identify
/// the model is [`ModelListing::Unlisted`], and an identified entry that states no
/// window declares nothing usable (a ceiling alone is not a window). Neither is
/// filled in from a neighbouring entry: a
/// listing that offers two plausible models is a refusal, not a coin toss.
///
/// When matching identifies nothing, one further mapping is tried: a former
/// default of this product that the endpoint has since renamed
/// ([`PRODUCT_RENAMED_DEFAULTS`]). It applies only when the listing carries the
/// id it names *and* that entry states a window — the same bar every other
/// identification clears — and it is reported as [`MatchKind::Alias`], naming
/// both ids. A listing without the target identifies nothing, as before.
pub fn resolve_model_metadata(body: &Value, model_id: &str) -> ModelListing {
    let Some(entries) = body.get("data").and_then(Value::as_array) else {
        // A bare descriptor carries no id of its own: it answers the caller's own
        // request, so there is nothing to identify.
        let (context_window, max_output_tokens) = declared_limits(body);
        return ModelListing::Identified(ModelMetadata {
            configured_id: model_id.to_string(),
            provider_id: model_id.to_string(),
            matched: MatchKind::Exact,
            declared: DeclaredLimits {
                context_window,
                max_output_tokens,
            },
            capabilities: crate::capabilities::DeclaredCapabilities::from_descriptor(body),
        });
    };
    let listed: Vec<&str> = entries
        .iter()
        .filter_map(|entry| entry.get("id").and_then(Value::as_str))
        .collect();
    let entry_declaration = |provider_id: &str| -> DeclaredLimits {
        entries
            .iter()
            .find(|entry| entry.get("id").and_then(Value::as_str) == Some(provider_id))
            .map(|entry| {
                let (context_window, max_output_tokens) = declared_limits(entry);
                DeclaredLimits {
                    context_window,
                    max_output_tokens,
                }
            })
            .unwrap_or_default()
    };
    // "Usable" for the rename alias means the entry states a window: the ceiling is derived.
    let entry_limits =
        |provider_id: &str| entry_declaration(provider_id).resolved(LimitSource::ProviderMetadata);
    let (provider_id, matched) = match match_model_id(model_id, &listed) {
        Ok(matched) => (matched.provider_id, matched.kind),
        Err(unmatched) => {
            // A former default of this product reaches the entry the endpoint
            // renamed it to, and only that: the target must be listed, and its
            // own entry must state a window (the ceiling is derived if it does not).
            let aliased = compatibility_alias(model_id)
                .and_then(|target| entry_limits(target).map(|_| target));
            match aliased {
                Some(target) => (target.to_string(), MatchKind::Alias),
                None => return ModelListing::Unlisted(unmatched),
            }
        }
    };
    let declared = entry_declaration(&provider_id);
    let capabilities = entries
        .iter()
        .find(|entry| entry.get("id").and_then(Value::as_str) == Some(provider_id.as_str()))
        .map(crate::capabilities::DeclaredCapabilities::from_descriptor)
        .unwrap_or_default();
    ModelListing::Identified(ModelMetadata {
        configured_id: model_id.to_string(),
        provider_id,
        matched,
        declared,
        capabilities,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn limits(window: u64, output: u64) -> ModelLimits {
        ModelLimits::declared(window, output).expect("declaration")
    }

    /// A declaration that states both numbers.
    fn stated(window: u64, output: u64) -> DeclaredLimits {
        DeclaredLimits {
            context_window: Some(window),
            max_output_tokens: Some(output),
        }
    }

    /// A declaration that states the window and nothing else — the shape Task A makes usable.
    fn window_only(window: u64) -> DeclaredLimits {
        DeclaredLimits {
            context_window: Some(window),
            max_output_tokens: None,
        }
    }

    #[test]
    fn the_command_line_declaration_wins_over_the_product_config_and_the_provider() {
        let resolved = resolve(
            "deepseek-v4",
            Declarations {
                command_line: stated(32_768, 4_096),
                product: stated(131_072, 8_192),
                provider: stated(65_536, 8_192),
            },
        )
        .expect("resolved");
        assert_eq!(resolved.source, LimitSource::CommandLine);
        assert_eq!(resolved.limits, limits(32_768, 4_096));
    }

    #[test]
    fn the_product_config_wins_over_the_provider_listing() {
        let resolved = resolve(
            "deepseek-v4",
            Declarations {
                product: stated(131_072, 8_192),
                provider: stated(65_536, 8_192),
                ..Declarations::default()
            },
        )
        .expect("resolved");
        assert_eq!(resolved.source, LimitSource::ProductModelConfig);
        assert_eq!(resolved.limits.context_window, 131_072);
    }

    /// A product config entry states what it knows: an entry with only a window declares only a
    /// window, and a zero is not a declaration of that limit.
    #[test]
    fn the_product_config_declares_what_an_entry_states() {
        let config = ProductModelConfig::from_json(
            r#"{"models": {
                "full": {"contextWindow": 32768, "maxOutputTokens": 4096},
                "half": {"contextWindow": 32768},
                "zero": {"contextWindow": 0, "maxOutputTokens": 4096}
            }}"#,
        )
        .expect("config parses");
        assert_eq!(config.declaration("full"), stated(32_768, 4_096));
        assert_eq!(
            config.declaration("half"),
            window_only(32_768),
            "one limit is a declaration of that limit, not of both"
        );
        assert_eq!(
            config.declaration("zero"),
            DeclaredLimits {
                context_window: None,
                max_output_tokens: Some(4_096),
            },
            "a zero window is not a window; the ceiling it also states is still stated"
        );
        assert_eq!(config.declaration("absent"), DeclaredLimits::default());
        let _ = limits;
    }

    /// A window alone declares the model. The output ceiling is **derived** from it by one stated
    /// rule, and the resolution says so — a derived ceiling is never presented as a model fact.
    #[test]
    fn a_window_alone_declares_the_model_and_the_output_is_derived() {
        let resolved = resolve(
            "deepseek-v4",
            Declarations {
                product: window_only(131_072),
                ..Declarations::default()
            },
        )
        .expect("a window is enough to start");
        assert_eq!(resolved.source, LimitSource::ProductModelConfig);
        assert_eq!(resolved.limits.context_window, 131_072);
        assert_eq!(resolved.limits.max_output_tokens, derived_output(131_072));
        assert_eq!(resolved.output, OutputResolution::DerivedFromWindow);
    }

    /// The derivation itself: a quarter of the window, floored at one token and bounded only by
    /// the window — there is no global 8 192 ceiling cutting a larger model's output.
    #[test]
    fn the_derived_output_is_a_stated_share_of_the_window() {
        assert_eq!(
            derived_output(131_072),
            32_768,
            "a quarter of the window, with no 8192 ceiling"
        );
        assert_eq!(derived_output(32_768), 8_192);
        assert_eq!(derived_output(1_048_576), 262_144);
        assert_eq!(derived_output(4_000), 1_000, "a quarter of the window");
        assert_eq!(derived_output(4), 1, "never zero");
        assert_eq!(derived_output(1), 1);
        for window in [1u64, 7, 100, 4_096, 32_768, 1_048_576] {
            let derived = derived_output(window);
            assert!(derived >= 1, "{window}: a ceiling of zero is not a ceiling");
            assert!(
                derived <= window,
                "{window}: {derived} cannot exceed the window it came from"
            );
        }
    }

    /// A declared output stays declared as-is — including the product DeepSeek catalog's
    /// 393 216-token declaration, which no 8 192 ceiling may clamp — and it may come from a
    /// different source than the window: the endpoint states the window, the product states the
    /// ceiling.
    #[test]
    fn a_declared_output_is_kept_and_says_where_it_came_from() {
        let deepseek = resolve(
            "deepseek-flash",
            Declarations {
                product: stated(1_048_576, 393_216),
                ..Declarations::default()
            },
        )
        .expect("resolved");
        assert_eq!(deepseek.limits.max_output_tokens, 393_216);
        assert_eq!(
            deepseek.output,
            OutputResolution::Declared(LimitSource::ProductModelConfig)
        );
        let resolved = resolve(
            "deepseek-v4",
            Declarations {
                product: DeclaredLimits {
                    context_window: None,
                    max_output_tokens: Some(8_192),
                },
                provider: window_only(200_000),
                ..Declarations::default()
            },
        )
        .expect("resolved");
        assert_eq!(
            resolved.source,
            LimitSource::ProviderMetadata,
            "the window's source"
        );
        assert_eq!(resolved.limits.context_window, 200_000);
        assert_eq!(resolved.limits.max_output_tokens, 8_192);
        assert_eq!(
            resolved.output,
            OutputResolution::Declared(LimitSource::ProductModelConfig),
            "the ceiling's source is stated separately from the window's"
        );
    }

    /// No source states a window → refused, and the refusal names **only** the window: the output
    /// is not something the user has to supply any more.
    #[test]
    fn a_model_with_no_window_is_refused_and_only_the_window_is_named() {
        let error = resolve(
            "mystery-model-7b",
            Declarations {
                product: DeclaredLimits {
                    context_window: None,
                    max_output_tokens: Some(4_096),
                },
                ..Declarations::default()
            },
        )
        .expect_err("an output without a window is not a startable model");
        assert_eq!(error.missing, vec!["contextWindow"]);
        let message = error.to_string();
        assert!(message.contains("mystery-model-7b"), "{message}");
        assert!(message.contains("--context-window"), "{message}");
        assert!(
            !message.contains("--max-output-tokens"),
            "the user is no longer asked for the ceiling: {message}"
        );
        // Nothing in the refusal offers a default value, and nothing claims an 8k window.
        for invented in [
            "16000", "16 000", "4096", "4 096", "8192", "8 192", "512", "1024",
        ] {
            assert!(
                !message.contains(invented),
                "{message} must not suggest {invented}"
            );
        }
    }

    /// A declaration that contradicts itself is still refused: one answer is part of one window.
    #[test]
    fn an_output_larger_than_its_window_is_still_refused() {
        let error = resolve(
            "broken-model",
            Declarations {
                product: stated(4_096, 8_192),
                ..Declarations::default()
            },
        )
        .expect_err("output larger than the window is not a usable declaration");
        let message = error.to_string();
        assert!(message.contains("broken-model"), "{message}");
        assert!(message.contains("8192"), "{message}");
        assert!(message.contains("4096"), "{message}");
    }

    /// A listing that states only a window declares the model: the derivation happens where the
    /// window is used, not inside the listing reader.
    #[test]
    fn a_listing_that_states_only_a_window_still_declares_the_model() {
        let body = serde_json::json!({
            "data": [{"id": "window-only", "context_length": 200_000}]
        });
        let listing = resolve_model_metadata(&body, "window-only");
        assert_eq!(listing.declared(), window_only(200_000));
        assert_eq!(
            listing.limits(),
            Some(limits(200_000, derived_output(200_000)))
        );
        // An entry with no window at all declares nothing usable, and says so.
        let bare = serde_json::json!({"data": [{"id": "bare", "top_provider": {"max_completion_tokens": 2048}}]});
        let listing = resolve_model_metadata(&bare, "bare");
        assert_eq!(
            listing.declared(),
            DeclaredLimits {
                context_window: None,
                max_output_tokens: Some(2_048),
            }
        );
        assert_eq!(listing.limits(), None, "an output is not a window");
    }

    #[test]
    fn a_product_config_that_is_not_a_model_table_is_refused() {
        for text in ["[]", "{}", r#"{"models": []}"#, "not json"] {
            let error =
                ProductModelConfig::from_json(text).expect_err(&format!("{text} must be refused"));
            assert!(!error.is_empty(), "{text}");
        }
    }

    #[test]
    fn the_descriptor_projection_reads_every_spelling_in_the_wild() {
        let cases = [
            (
                serde_json::json!({"contextWindow": 131072, "maxOutputTokens": 8192}),
                (131_072, 8_192),
            ),
            (
                serde_json::json!({"context_window": 32768, "max_output_tokens": 4096}),
                (32_768, 4_096),
            ),
            (
                serde_json::json!({"context_length": 65536, "top_provider": {"max_completion_tokens": 2048}}),
                (65_536, 2_048),
            ),
            (
                serde_json::json!({"max_model_len": 32768, "limit": {"output": 1024}}),
                (32_768, 1_024),
            ),
            (
                serde_json::json!({"max_context_length": 8192, "capabilities": {"maxOutputTokens": 512}}),
                (8_192, 512),
            ),
        ];
        for (declaration, expected) in cases {
            assert_eq!(
                declared_limits(&declaration),
                (Some(expected.0), Some(expected.1)),
                "{declaration}"
            );
        }
    }

    #[test]
    fn the_listing_projection_finds_the_model_and_declares_nothing_else() {
        let body = serde_json::json!({
            "data": [
                {"id": "small", "context_length": 8192, "top_provider": {"max_completion_tokens": 1024}},
                {"id": "large", "context_length": 131072, "top_provider": {"max_completion_tokens": 8192}}
            ]
        });
        let listing = resolve_model_metadata(&body, "large");
        assert_eq!(listing.limits(), Some(limits(131_072, 8_192)));
        assert_eq!(
            listing,
            ModelListing::Identified(ModelMetadata {
                configured_id: "large".into(),
                provider_id: "large".into(),
                matched: MatchKind::Exact,
                declared: stated(131_072, 8_192),
                capabilities: crate::capabilities::DeclaredCapabilities::default(),
            })
        );
        assert_eq!(listing.diagnostic(), None, "an exact id needs no mapping");
        // A listed model with no limits in its entry declares nothing.
        let bare = serde_json::json!({"data": [{"id": "bare"}]});
        let listing = resolve_model_metadata(&bare, "bare");
        assert_eq!(listing.limits(), None);
        let diagnostic = listing.diagnostic().expect("a listed entry with no window");
        assert!(diagnostic.contains("\"bare\""), "{diagnostic}");
        assert!(diagnostic.contains("declares no usable"), "{diagnostic}");
        // A bare descriptor is accepted too: it carries no id, so it answers the
        // caller's own request.
        let listing = resolve_model_metadata(
            &serde_json::json!({"contextWindow": 32768, "maxOutputTokens": 4096}),
            "any",
        );
        assert_eq!(listing.limits(), Some(limits(32_768, 4_096)));
        assert_eq!(
            listing,
            ModelListing::Identified(ModelMetadata {
                configured_id: "any".into(),
                provider_id: "any".into(),
                matched: MatchKind::Exact,
                declared: stated(32_768, 4_096),
                capabilities: crate::capabilities::DeclaredCapabilities::default(),
            })
        );
    }

    /// A stated ceiling larger than its own window cannot be used, but the window can: the
    /// ceiling is derived instead of the model being thrown away. `ModelLimits` itself still
    /// refuses the contradictory pair, so nothing downstream sees it.
    #[test]
    fn a_ceiling_larger_than_its_window_falls_back_to_the_derived_one() {
        assert_eq!(
            resolve_model_metadata(
                &serde_json::json!({"contextWindow": 4096, "maxOutputTokens": 8192}),
                "any",
            )
            .limits(),
            Some(limits(4_096, derived_output(4_096)))
        );
        assert!(ModelLimits::declared(0, 1).is_err());
        assert!(ModelLimits::declared(1, 0).is_err());
        assert!(ModelLimits::declared(4_096, 8_192).is_err());
    }

    /// The listing a real OpenAI-compatible endpoint answers with for this
    /// product: two ids, both declaring the same window.
    fn real_listing() -> Value {
        serde_json::json!({
            "data": [
                {"id": "deepseek-flash", "context_length": 1_048_576, "top_provider": {"max_completion_tokens": 393_216}},
                {"id": "deepseek-v4-pro", "context_length": 1_048_576, "top_provider": {"max_completion_tokens": 393_216}}
            ]
        })
    }

    #[test]
    fn the_configured_id_reaches_the_entry_the_endpoint_lists_under_its_own_spelling() {
        // The product config names the model differently from the endpoint; the
        // declaration is still the endpoint's, and the diagnostic says which entry.
        let listing = resolve_model_metadata(&real_listing(), "DeepSeek-V4-Pro");
        assert_eq!(listing.limits(), Some(limits(1_048_576, 393_216)));
        let ModelListing::Identified(metadata) = &listing else {
            panic!("one spelling variant must be identified: {listing:?}");
        };
        assert_eq!(metadata.configured_id, "DeepSeek-V4-Pro");
        assert_eq!(metadata.provider_id, "deepseek-v4-pro");
        assert_eq!(metadata.matched, MatchKind::Normalized);
        let diagnostic = listing.diagnostic().expect("a mapping to report");
        assert!(
            diagnostic.contains("\"DeepSeek-V4-Pro\" → the endpoint's entry \"deepseek-v4-pro\""),
            "{diagnostic}"
        );
        assert!(diagnostic.contains("1048576"), "{diagnostic}");
        assert!(diagnostic.contains("393216"), "{diagnostic}");
    }

    #[test]
    fn the_declaration_still_comes_from_the_identified_provider_entry() {
        // Two entries with the same version numbers and different windows: the
        // limits must be the identified entry's, not the neighbour's, and the
        // source stays the provider.
        let body = serde_json::json!({
            "data": [
                {"id": "deepseek-v4-pro-lite", "contextWindow": 65536, "maxOutputTokens": 8192},
                {"id": "deepseek-v4-pro", "contextWindow": 1_048_576, "maxOutputTokens": 393_216}
            ]
        });
        let listing = resolve_model_metadata(&body, "deepseek-v4.pro");
        assert_eq!(
            listing.limits(),
            Some(limits(1_048_576, 393_216)),
            "the near miss that leads is the pro entry"
        );
        let resolved = resolve(
            "deepseek-v4.pro",
            Declarations {
                provider: listing.declared(),
                ..Declarations::default()
            },
        )
        .expect("the provider declared it");
        assert_eq!(resolved.source, LimitSource::ProviderMetadata);
        assert_eq!(resolved.limits, limits(1_048_576, 393_216));
    }

    #[test]
    fn an_ambiguous_listing_is_refused_with_both_ids_named() {
        let body = serde_json::json!({
            "data": [
                {"id": "deepseek-v4-pro", "contextWindow": 1_048_576, "maxOutputTokens": 393_216},
                {"id": "models/DeepSeek_V4_Pro", "contextWindow": 65536, "maxOutputTokens": 8192}
            ]
        });
        let listing = resolve_model_metadata(&body, "DeepSeek-V4-Pro");
        assert_eq!(listing.limits(), None);
        let diagnostic = listing.diagnostic().expect("a refusal to report");
        assert!(diagnostic.contains("\"DeepSeek-V4-Pro\""), "{diagnostic}");
        assert!(diagnostic.contains("deepseek-v4-pro"), "{diagnostic}");
        assert!(
            diagnostic.contains("models/DeepSeek_V4_Pro"),
            "{diagnostic}"
        );
        assert!(diagnostic.contains("guess"), "{diagnostic}");
    }

    #[test]
    fn a_listing_that_does_not_offer_the_model_is_refused_not_filled_in() {
        let listing = resolve_model_metadata(&real_listing(), "deepseek-v4-mini");
        assert_eq!(listing.limits(), None);
        let diagnostic = listing.diagnostic().expect("a refusal to report");
        assert!(diagnostic.contains("\"deepseek-v4-mini\""), "{diagnostic}");
        assert!(diagnostic.contains("\"deepseek-flash\""), "{diagnostic}");
        assert!(diagnostic.contains("\"deepseek-v4-pro\""), "{diagnostic}");
        assert!(diagnostic.contains("--context-window"), "{diagnostic}");
    }

    /// The same listing, with the two entries declaring *different* windows, so
    /// a test can tell which entry a value was read from.
    fn split_listing() -> Value {
        serde_json::json!({
            "data": [
                {"id": "deepseek-flash", "context_window": 1_048_576, "max_output_tokens": 393_216},
                {"id": "deepseek-v4-pro", "context_window": 65_536, "max_output_tokens": 8_192}
            ]
        })
    }

    #[test]
    fn the_product_former_default_reaches_the_entry_the_endpoint_lists_today() {
        // `deepseek-v4-flash` is the default this product shipped; the endpoint
        // lists the same model as `deepseek-flash` (a real response answered
        // `model: "deepseek-flash"` to a request that named `deepseek-v4-flash`).
        // Dim's version gate refuses that near miss on purpose, so the mapping is
        // a declared alias — and the window is the *listed* entry's, not a
        // constant and not the neighbouring model's.
        let listing = resolve_model_metadata(&split_listing(), "deepseek-v4-flash");
        let ModelListing::Identified(metadata) = &listing else {
            panic!("the product's former default must reach its listed id: {listing:?}");
        };
        assert_eq!(metadata.configured_id, "deepseek-v4-flash");
        assert_eq!(metadata.provider_id, "deepseek-flash");
        assert_eq!(metadata.matched, MatchKind::Alias);
        assert_eq!(listing.limits(), Some(limits(1_048_576, 393_216)));
        let diagnostic = listing.diagnostic().expect("a mapping to report");
        assert!(
            diagnostic.contains("\"deepseek-v4-flash\" → the endpoint's entry \"deepseek-flash\""),
            "{diagnostic}"
        );
        assert!(diagnostic.contains("alias"), "{diagnostic}");
        assert!(diagnostic.contains("1048576"), "{diagnostic}");
        assert!(diagnostic.contains("393216"), "{diagnostic}");
        // The provider source is what the run then uses, as for any other
        // identified entry.
        let resolved = resolve(
            "deepseek-v4-flash",
            Declarations {
                provider: listing.declared(),
                ..Declarations::default()
            },
        )
        .expect("the aliased entry declared the limits");
        assert_eq!(resolved.source, LimitSource::ProviderMetadata);
        assert_eq!(resolved.limits, limits(1_048_576, 393_216));
    }

    #[test]
    fn a_former_default_whose_listed_id_is_absent_is_still_refused() {
        // The alias names one id; a listing that does not carry it leaves the
        // configured model unidentified, and the neighbouring window is not a
        // substitute.
        let body = serde_json::json!({
            "data": [
                {"id": "deepseek-v4-pro", "context_window": 1_048_576, "max_output_tokens": 393_216}
            ]
        });
        let listing = resolve_model_metadata(&body, "deepseek-v4-flash");
        assert_eq!(listing.limits(), None);
        assert!(
            matches!(listing, ModelListing::Unlisted(_)),
            "an absent target is not an identification: {listing:?}"
        );
        let diagnostic = listing.diagnostic().expect("a refusal to report");
        assert!(diagnostic.contains("\"deepseek-v4-flash\""), "{diagnostic}");
        assert!(diagnostic.contains("\"deepseek-v4-pro\""), "{diagnostic}");
        assert!(diagnostic.contains("--context-window"), "{diagnostic}");
    }

    #[test]
    fn a_former_default_whose_listed_id_declares_no_window_is_not_adopted() {
        // The target is there, but its entry declares nothing usable: adopting the
        // alias would still need a window from somewhere else, so the run is
        // refused instead.
        let body = serde_json::json!({
            "data": [
                {"id": "deepseek-flash"},
                {"id": "deepseek-v4-pro", "context_window": 65_536, "max_output_tokens": 8_192}
            ]
        });
        let listing = resolve_model_metadata(&body, "deepseek-v4-flash");
        assert_eq!(listing.limits(), None);
        assert!(
            matches!(listing, ModelListing::Unlisted(_)),
            "an entry with no window is not an adoption: {listing:?}"
        );
        assert!(listing.diagnostic().is_some(), "{listing:?}");
    }

    #[test]
    fn the_alias_is_exact_and_never_outranks_a_listed_id() {
        // A listing that spells the legacy id itself is matched as that entry,
        // with no alias involved.
        let body = serde_json::json!({
            "data": [
                {"id": "deepseek-flash", "context_window": 1_048_576, "max_output_tokens": 393_216},
                {"id": "deepseek-v4-flash", "context_window": 32_768, "max_output_tokens": 4_096}
            ]
        });
        let listing = resolve_model_metadata(&body, "deepseek-v4-flash");
        assert_eq!(
            listing.limits(),
            Some(limits(32_768, 4_096)),
            "the entry the configured id names wins over the alias"
        );
        assert_eq!(
            listing.diagnostic(),
            None,
            "an exact id needs no mapping: {listing:?}"
        );
        // The alias is one literal id, not a class of spellings: a differently
        // spelled legacy id is refused rather than aliased by resemblance.
        let listing = resolve_model_metadata(&split_listing(), "DeepSeek-V4-Flash");
        assert_eq!(listing.limits(), None);
        assert!(matches!(listing, ModelListing::Unlisted(_)), "{listing:?}");
    }
}
