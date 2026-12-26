//! The shared provider factory (F2 §8): one model target → one provider + LoopConfig.
//!
//! Three callers will exist, and they must not each invent their own provider:
//!
//! * `main.rs` at launch, from command-line/product/provider declarations;
//! * a spawned child whose parent named a fish-school role, from the **committed connections
//!   directory as of that spawn**;
//! * (F3) any future batch spawn, through the same child path.
//!
//! So the *construction* lives here and only here. What stays outside is **inference**: which
//! protocol defaults apply, when a discovery request is allowed, which declaration source wins.
//! `main.rs` keeps that logic (it is about a launch), and the child path has none of it — a role
//! is a reference into a document that already states protocol, endpoint, model and facts, so
//! there is nothing to infer and nothing to guess.
//!
//! What a provider needs, and where each piece comes from for a role child:
//!
//! | piece | source |
//! |---|---|
//! | protocol, base URL | the connection `modelRef.connectionId` names |
//! | model id | `modelRef.modelId` |
//! | context window, max output | that model's `facts` (`contextWindow`, `maxOutputTokens`) |
//! | image/tool/thinking | the same `facts`, three-state (unknown stays unknown) |
//! | declared reasoning levels | the same `facts` (`reasoningEfforts`); the *level this run wants* is a launch intent (`--reasoning-effort`), never a fact of the document |
//! | credential | the environment variable [`credential_env_name`] names — **never** the parent's |
//!
//! A missing piece is a refusal, not a default: a child that runs on an invented window, or on
//! the parent's key while its role names another connection, is telling the user it used a
//! model it never reached.

use std::cmp::Ordering;
use std::sync::Arc;

use serde_json::Value;
use sha2::{Digest, Sha256};

use pet_kernel::ports::{CapabilityState, ModelCapabilities, ModelLimits, Provider};
use pet_providers::{AuthMode, ReasoningEffort, ReasoningEfforts};

use crate::tasks::model::ExecSnapshot;

/// Why a model target could not be turned into a provider.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum FactoryError {
    /// The connection named by the reference is not in the document.
    UnknownConnection { connection_id: String },
    /// The model is not listed on that connection.
    UnknownModel {
        connection_id: String,
        model_id: String,
    },
    /// The connection speaks a protocol this build cannot encode.
    UnsupportedProtocol { protocol: String },
    /// The connection states no endpoint, or one that is not http(s).
    BadBaseUrl {
        connection_id: String,
        base_url: String,
    },
    /// The model's facts do not state a **context window** (the one fact this build cannot
    /// derive: the output ceiling is its own decision, the window is the model's).
    UndeclaredLimits { model_id: String, reason: String },
    /// The role's key is not in the environment. Deliberately **not** a fallback to the
    /// parent's key: a child that silently borrows another connection's credential is using
    /// something the user never granted it.
    MissingCredential { env: String },
    /// The connection states an `authMode` this build cannot read. Refused rather than
    /// rounded to the default: `bearer` for a typo would send a credential the user asked
    /// not to send, and `none` would stop sending one they need.
    BadAuthMode {
        connection_id: String,
        value: String,
    },
    /// The connection declares `authMode: none`, but the adapter for its protocol has no such
    /// switch (only the OpenAI-shaped adapters — Chat Completions and Responses — do).
    /// Refused by name instead of silently sending — or silently withholding — a credential
    /// header.
    UnsupportedAuthMode { protocol: String },
    /// The adapter refused the construction for another reason (an unusable endpoint value).
    Provider { reason: String },
}

impl std::fmt::Display for FactoryError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            FactoryError::UnknownConnection { connection_id } => write!(
                formatter,
                "the connection `{connection_id}` is not in the connections directory"
            ),
            FactoryError::UnknownModel {
                connection_id,
                model_id,
            } => write!(formatter, "`{model_id}` is not listed on `{connection_id}`"),
            FactoryError::UnsupportedProtocol { protocol } => {
                write!(formatter, "`{protocol}` has no adapter in this build")
            }
            FactoryError::BadBaseUrl {
                connection_id,
                base_url,
            } => write!(
                formatter,
                "`{connection_id}` states {base_url:?} as its endpoint; a provider needs an \
                 http(s) URL"
            ),
            FactoryError::UndeclaredLimits { model_id, reason } => write!(
                formatter,
                "`{model_id}` has no context window in its facts: {reason}. State contextWindow \
                 for it (设置 › 模型 › 能力声明) — this build will not invent a window. The \
                 maxOutputTokens ceiling is **not** something to supply: it is decided here \
                 (a conservative share of the window) unless a source states one"
            ),
            FactoryError::MissingCredential { env } => write!(
                formatter,
                "no API key for this connection: the harness reads it from the {env} environment \
                 variable. It deliberately does not fall back to another connection's key"
            ),
            FactoryError::BadAuthMode {
                connection_id,
                value,
            } => write!(
                formatter,
                "`{connection_id}` states {value:?} as its authMode; this build knows only {}. \
                 Nothing is inferred from the endpoint — a local address is not a credential \
                 statement",
                AuthMode::spellings()
            ),
            FactoryError::UnsupportedAuthMode { protocol } => write!(
                formatter,
                "`{protocol}` cannot be told to send no credentials: only the {} adapters have \
                 an authMode, because those are the wires a local engine speaks. Leave authMode \
                 as `bearer` for this connection, or use `openai_chat` with --base-url naming \
                 the engine",
                pet_providers::NONE_AUTH_PROTOCOLS.join(", ")
            ),
            FactoryError::Provider { reason } => write!(formatter, "{reason}"),
        }
    }
}

impl std::error::Error for FactoryError {}

/// Everything one provider needs, resolved from a **single** source document.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ModelTarget {
    pub connection_id: String,
    pub model_id: String,
    pub protocol: String,
    pub base_url: String,
    /// The endpoint, normalized for the cache identity (see [`endpoint_identity`]).
    ///
    /// Resolved once, where the endpoint was chosen, and carried beside the URL it describes: a
    /// second normalization in the loop would be a second answer to "which deployment is this".
    pub endpoint: String,
    /// Digest over that endpoint including its query (see [`endpoint_identity`]).
    pub endpoint_digest: String,
    /// The environment variable this connection's key is read from.
    pub api_key_env: String,
    /// How this connection's requests authenticate (`connections[].authMode`).
    ///
    /// [`AuthMode::Bearer`] unless the document says otherwise, which is what every
    /// connection saved before the field existed means. The mode is a **document fact** and
    /// nothing else: not the endpoint's hostname, not a model name.
    pub auth_mode: AuthMode,
    pub limits: ModelLimits,
    pub capabilities: ModelCapabilities,
    /// 这次运行要的思考档位（`serve --reasoning-effort`）。意图，不是能力。
    ///
    /// 只有讲 `reasoning_effort` / `reasoning.effort` 的两种适配器读它；其余协议没有这个
    /// 字段，写上去等于替端点编了一个它不认的参数。
    pub reasoning_effort: ReasoningEffort,
    /// 这个模型**声明**接受哪些档位（`reasoningEfforts`）。空集合 = 没人声明过，一个都不发。
    pub declared_reasoning_efforts: ReasoningEfforts,
}

impl ModelTarget {
    /// 给目标补上档位与它的声明。
    ///
    /// 单独一个方法，而不是给每个构造点再加两个参数：窗口、能力、档位分别由不同的解析决定，
    /// 而档位只对其中两种协议有意义，写在这里调用点才看得出“这一条给不给档位”。
    pub fn with_reasoning(
        mut self,
        effort: ReasoningEffort,
        declared: ReasoningEfforts,
    ) -> ModelTarget {
        self.reasoning_effort = effort;
        self.declared_reasoning_efforts = declared;
        self
    }
}

/// The endpoint a target dials, as the cache identity may state it.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct EndpointIdentity {
    /// `scheme://host[:port]/path` — readable, and safe to publish.
    pub endpoint: String,
    /// `sha256:<hex>` over the same text plus its query, canonically ordered.
    pub endpoint_digest: String,
}

/// Normalizes an endpoint into the two facts the cache identity states about it.
///
/// Why this exists at all: the epoch named the adapter (`openai_chat`) and not the deployment,
/// so one adapter pointed at two providers was **one** cache domain, and a hit rate measured on
/// one described the other (CACHE review P2-1, `endpoint-identity-gap`).
///
/// What is kept and what is dropped, and why the split is not negotiable:
///
/// - **Kept**, because each of them selects a different cache at the provider: `scheme`
///   (lowercased), `host` (lowercased), `port` (a default port for the scheme is dropped, since
///   `https://h:443/` and `https://h/` are the same deployment), and the `path` (kept byte for
///   byte — `/v1` and `/openai/deployments/x` are different endpoints, and `//` is not `/`).
/// - **Dropped from the readable form**: userinfo and fragment. They are not part of any
///   provider's cache key, and a password in `https://user:pass@host` must never reach an event.
/// - **Kept only as a digest**: the query. `?api-version=` changes the deployment's behaviour
///   and therefore its cache; `?key=…` is a credential. So the query enters the hash in
///   canonical (sorted) order and is never written out.
///
/// A string this build cannot read as a URL gets no readable endpoint and a digest over what was
/// written: two different unreadable strings are still two domains, and the same one is stable.
pub fn endpoint_identity(raw: &str) -> EndpointIdentity {
    let trimmed = raw.trim();
    let digest_of = |text: &str| {
        let mut hasher = Sha256::new();
        hasher.update(b"pet-harness/endpoint/");
        hasher.update(text.as_bytes());
        let digest = hasher.finalize();
        let hex: String = digest.iter().map(|byte| format!("{byte:02x}")).collect();
        format!("sha256:{hex}")
    };
    let Some((scheme, rest)) = trimmed.split_once("://") else {
        return EndpointIdentity {
            endpoint: String::new(),
            endpoint_digest: digest_of(trimmed),
        };
    };
    let scheme = scheme.to_ascii_lowercase();
    // The fragment selects nothing on the server; the query does, so it is taken first.
    let without_fragment = rest.split('#').next().unwrap_or("");
    let (authority_and_path, query) = match without_fragment.split_once('?') {
        Some((head, query)) => (head, Some(query)),
        None => (without_fragment, None),
    };
    let (authority, path) = match authority_and_path.find('/') {
        Some(at) => (&authority_and_path[..at], &authority_and_path[at..]),
        None => (authority_and_path, "/"),
    };
    // Everything before the last `@` is userinfo: dropped, never stated.
    let host_port = authority.rsplit('@').next().unwrap_or("");
    let (host, port) = split_host_port(host_port);
    let host = host.to_ascii_lowercase();
    let port = port.filter(|port| !is_default_port(&scheme, *port));
    let authority = match port {
        Some(port) => format!("{host}:{port}"),
        None => host,
    };
    let endpoint = format!("{scheme}://{authority}{path}");
    let query = query.filter(|query| !query.is_empty());
    let full = match query {
        Some(query) => {
            let mut pairs: Vec<&str> = query.split('&').filter(|pair| !pair.is_empty()).collect();
            // Sorted, because the order of query parameters selects nothing: two spellings of
            // one URL must be one digest, or a cosmetic rewrite would open a new epoch.
            pairs.sort_unstable();
            if pairs.is_empty() {
                endpoint.clone()
            } else {
                format!("{endpoint}?{}", pairs.join("&"))
            }
        }
        None => endpoint.clone(),
    };
    EndpointIdentity {
        endpoint,
        endpoint_digest: digest_of(&full),
    }
}

/// `host[:port]`, with the brackets an IPv6 literal needs kept in the host.
fn split_host_port(authority: &str) -> (String, Option<u16>) {
    if let Some(rest) = authority.strip_prefix('[') {
        // `[::1]:8080` — the colons inside the brackets are not a port separator.
        return match rest.split_once(']') {
            Some((host, after)) => (
                format!("[{host}]"),
                after
                    .strip_prefix(':')
                    .and_then(|port| port.parse::<u16>().ok()),
            ),
            None => (authority.to_string(), None),
        };
    }
    match authority.rsplit_once(':') {
        Some((host, port)) => match port.parse::<u16>() {
            Ok(port) => (host.to_string(), Some(port)),
            // Not a number: it is part of the host, not a port this build can read.
            Err(_) => (authority.to_string(), None),
        },
        None => (authority.to_string(), None),
    }
}

/// The port a scheme already implies. Dropping it is not a normalization of convenience: the
/// same deployment answered on `https://h:443/x` and `https://h/x`, and giving them two epochs
/// would split one cache domain in two.
fn is_default_port(scheme: &str, port: u16) -> bool {
    matches!((scheme, port), ("http", 80) | ("https", 443))
}

/// One target built from a **frozen** execution snapshot (F3 Task 2 resume).
///
/// This is a second *entry* to the same construction, not a second algorithm: the limits go
/// through [`pet_kernel::ports::ModelLimits::declared`], the capabilities through the same
/// `resolve_capabilities` the document path uses, and the protocol/endpoint come from the
/// snapshot instead of the document — because the child that snapshot belongs to ran with them.
///
/// A snapshot that cannot state its protocol, its endpoint and a **window** is refused:
/// rebuilding from half a record would be a guess about what a child runs as. The ceiling may be
/// absent from an older row and is then derived from that row's own window — never re-read from
/// today's directory, and never re-derived when the row already recorded one (F3 Task 2).
pub fn target_from_snapshot(snapshot: &ExecSnapshot) -> Result<ModelTarget, FactoryError> {
    let protocol = snapshot
        .protocol
        .clone()
        .filter(|text| !text.is_empty())
        .ok_or_else(|| FactoryError::UndeclaredLimits {
            model_id: snapshot.model_id.clone(),
            reason: "the execution snapshot records no protocol".to_string(),
        })?;
    let base_url = snapshot
        .base_url
        .clone()
        .filter(|text| !text.is_empty())
        .ok_or_else(|| FactoryError::BadBaseUrl {
            connection_id: snapshot.connection_id.clone().unwrap_or_default(),
            base_url: String::new(),
        })?;
    if !(base_url.starts_with("https://") || base_url.starts_with("http://")) {
        return Err(FactoryError::BadBaseUrl {
            connection_id: snapshot.connection_id.clone().unwrap_or_default(),
            base_url,
        });
    }
    let window = snapshot
        .context_window
        .ok_or_else(|| FactoryError::UndeclaredLimits {
            model_id: snapshot.model_id.clone(),
            reason: "the execution snapshot records no context window".to_string(),
        })?;
    // AUTO-MODEL P2-1: the snapshot is a **frozen fact**, so a row that contradicts itself is
    // refused here, exactly as the launch path refuses the same contradiction
    // (`pet_providers::resolve`). `DeclaredLimits::resolved` would answer it by deriving a
    // ceiling from the window, which is a silent rewrite of the fact the row recorded — the same
    // bad declaration then starts on one path and "works" on the other.
    let recorded_output = snapshot.max_output_tokens.filter(|output| *output > 0);
    if let Some(output) = recorded_output {
        if output > window {
            return Err(FactoryError::UndeclaredLimits {
                model_id: snapshot.model_id.clone(),
                reason: format!(
                    "the execution snapshot contradicts itself: maxOutputTokens ({output}) is \
                     larger than the context window ({window}), and one answer is part of the \
                     same window, so this row cannot be resumed — it states a model nobody \
                     declared, and a resume may not derive a ceiling over a recorded fact"
                ),
            });
        }
    }
    // The ceiling comes from the snapshot **as it was frozen**: a snapshot that recorded a
    // derived ceiling keeps that number and its label, and one written before a ceiling was
    // recorded derives it from the same window, never from today's directory (F3 Task 2:
    // a resume continues what the child ran as).
    let output = recorded_output;
    let endpoint = endpoint_identity(&base_url);
    let resolved = pet_providers::DeclaredLimits {
        context_window: Some(window),
        max_output_tokens: output,
    }
    .resolved(pet_providers::LimitSource::ExecutionSnapshot)
    .ok_or_else(|| FactoryError::UndeclaredLimits {
        model_id: snapshot.model_id.clone(),
        reason: "the execution snapshot's window cannot carry a ceiling".to_string(),
    })?;
    let limits = resolved.limits;
    let facts = snapshot.facts.clone();
    let declared = pet_providers::DeclaredCapabilities {
        image_input: capability_from_fact(&facts, "imageInput"),
        tool_calling: capability_from_fact(&facts, "toolCalling"),
        thinking: capability_from_fact(&facts, "thinking"),
        reasoning_efforts: efforts_from_fact(&facts, "reasoningEfforts"),
    };
    let capabilities = pet_providers::resolve_capabilities(
        limits,
        pet_providers::DeclaredCapabilities::default(),
        declared,
        pet_providers::DeclaredCapabilities::default(),
    )
    .capabilities();
    Ok(ModelTarget {
        connection_id: snapshot.connection_id.clone().unwrap_or_default(),
        model_id: snapshot.model_id.clone(),
        protocol,
        endpoint: endpoint.endpoint.clone(),
        endpoint_digest: endpoint.endpoint_digest.clone(),
        base_url: snapshot.base_url.clone().unwrap_or_default(),
        api_key_env: snapshot
            .connection_id
            .as_deref()
            .map(credential_env_name)
            .unwrap_or_default(),
        // 快照冻结的是"这个孩子当初怎么认证"。老行没有这个字段 = `bearer`：那时它也是唯一
        // 存在的一种方式，所以这不是猜，是那行写成时的全部可能。读不懂的拼写**不**回退，
        // 由 `auth_mode_of_snapshot` 拒绝 —— 一个说不清自己怎么认证的孩子不能续跑。
        auth_mode: auth_mode_of_snapshot(snapshot)?,
        limits,
        capabilities,
        // 一份快照冻结的是这个孩子的模型事实；档位是那一次运行的意图，没有被冻结过，
        // 所以恢复出来的孩子不表态（端点的默认就是它当初的默认）。声明跟着事实走。
        reasoning_effort: ReasoningEffort::Unspecified,
        declared_reasoning_efforts: efforts_from_fact(&snapshot.facts, "reasoningEfforts")
            .unwrap_or_default(),
    })
}

/// The environment variable name a connection's key is read from.
///
/// Pure and total: the same connection id produces the same name in Rust and in the product
/// (F2 Task 3 derives it in Python with this same rule — a digest, so punctuation in an id
/// cannot produce an invalid variable name, and sixteen hex characters make a collision a
/// deliberate act rather than an accident).
///
/// The **connection** decides, not the role and not the model: two roles on one connection
/// share one key, and a role whose connection is not the parent's can never see the parent's.
pub fn credential_env_name(connection_id: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(b"pet-harness/connection-credential/");
    hasher.update(connection_id.as_bytes());
    let digest = hasher.finalize();
    let hex: String = digest
        .iter()
        .take(8)
        .map(|byte| format!("{byte:02x}"))
        .collect();
    format!("PET_HARNESS_CONN_KEY_{}", hex.to_uppercase())
}

/// Reads one model's three-state capabilities out of its `facts`.
///
/// The document's spelling is `{"state": "supported"|"unsupported"|"unknown", "value": …}`;
/// anything else (a missing entry, an unreadable state) is `None` = "nobody declared it", which
/// the shared resolution then reports as `Unknown`. A fact that cannot be read must never become
/// a `false`: that would narrow a model's ability on the strength of a typo.
fn capability_from_fact(facts: &Value, key: &str) -> Option<CapabilityState> {
    let entry = facts.get(key)?;
    match entry.get("state").and_then(Value::as_str) {
        Some("supported") => Some(CapabilityState::Supported),
        Some("unsupported") => Some(CapabilityState::Unsupported),
        _ => None,
    }
}

/// 档位声明从一份事实里读出来：`{"value": ["low","high"]}`、裸数组或 `"low,high"` 都认。
///
/// 读不懂就是「没声明」—— 与能力那三个事实同一条规则：文档里没有的，不由这个函数发明。
/// 这条路径是目录文档与执行快照共用的那一份 facts。
fn efforts_from_fact(facts: &Value, key: &str) -> Option<ReasoningEfforts> {
    let entry = facts.get(key)?;
    let value = entry.get("value").unwrap_or(entry);
    let names: Vec<&str> = match value {
        Value::Array(items) => items.iter().filter_map(Value::as_str).collect(),
        Value::String(text) => text.split(',').collect(),
        _ => return None,
    };
    ReasoningEfforts::parse_names(names).ok()
}

/// A size from one fact: `{"value": N}` (or a bare number), positive whole only.
fn positive_from_fact(facts: &Value, key: &str) -> Option<u64> {
    let entry = facts.get(key)?;
    let value = entry.get("value").unwrap_or(entry);
    match value {
        Value::Number(number) => number.as_u64().filter(|value| *value > 0),
        _ => None,
    }
}

/// One connection document's `authMode`, as a mode this build can honour.
///
/// The reading rule is not restated here: [`pet_providers::auth_mode_of_connection`] owns it,
/// and the save-time validator plus the describe snapshot ask the same function. Absent (or
/// `null`) is [`AuthMode::Bearer`] — that is literally what every connection saved before the
/// field existed meant, so reading it that way is not a default standing in for a fact.
/// Anything else must be one of the two spellings: a mode nobody knows — the empty string
/// included — is refused, never rounded to one of them.
fn auth_mode_of_document(
    connection: &Value,
    connection_id: &str,
) -> Result<AuthMode, FactoryError> {
    let stated = connection
        .as_object()
        .ok_or_else(|| FactoryError::BadAuthMode {
            connection_id: connection_id.to_string(),
            value: connection.to_string(),
        })?;
    pet_providers::auth_mode_of_connection(stated).map_err(|value| FactoryError::BadAuthMode {
        connection_id: connection_id.to_string(),
        value,
    })
}

/// The same fact, frozen into an execution snapshot at spawn.
///
/// `None` is the old row (and the `bearer` child, whose snapshot writes no field at all):
/// the only mode such a row could have run under. A frozen **empty string** is a stated value
/// nobody can honour, so it is refused exactly as a typo is — the document side refuses it
/// too, and two seams that answer the same input differently are two vocabularies.
fn auth_mode_of_snapshot(snapshot: &ExecSnapshot) -> Result<AuthMode, FactoryError> {
    AuthMode::from_field(snapshot.auth_mode.as_deref()).map_err(|value| FactoryError::BadAuthMode {
        connection_id: snapshot.connection_id.clone().unwrap_or_default(),
        value,
    })
}

/// The field a spawn snapshot **writes** for one connection entry — the inverse of
/// [`auth_mode_of_snapshot`].
///
/// `bearer` writes nothing: the default is stated by the absence of the field, which is what
/// every row written before this field existed does, so a bearer child's row stays
/// byte-identical to one from a build that never knew the field. `none` is written as its one
/// spelling. An unreadable statement is frozen **as written** instead of dropped: a resume then
/// refuses it by name, where dropping it would silently promote the child to `bearer` — the
/// rounding this field refuses on every other seam.
pub fn frozen_auth_mode(connection: &Value) -> Option<String> {
    let connection = connection.as_object()?;
    match pet_providers::auth_mode_of_connection(connection) {
        Ok(AuthMode::Bearer) => None,
        Ok(mode) => Some(mode.as_str().to_string()),
        Err(stated) => Some(stated),
    }
}

/// One model the automatic fish-school dispatcher may assign to a child.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AutoModelChoice {
    pub connection_id: String,
    pub model_id: String,
    pub protocol: String,
    /// Why this candidate was selected (main reference or ranked fallback).
    pub selection_reason: String,
    /// Candidates skipped before it, with their reasons. Names and reasons only; no key
    /// values and no raw tool arguments.
    pub excluded_candidates: Vec<String>,
}

/// Why one candidate `(connection, model)` was not eligible, for the refusal sentence.
///
/// Automatic roles must call tools, so only a model that **declares** tool calling supported
/// is eligible. `Unknown` (including a missing fact) is refused like `Unsupported`: treating
/// an undeclared capability as supported is how an automatic child lands on a model that
/// cannot call tools at all.
fn auto_candidate_blocker(target: &ModelTarget) -> Option<String> {
    match target.capabilities.tool_calling {
        CapabilityState::Supported => {}
        CapabilityState::Unsupported => {
            return Some(format!(
                "`{}` on `{}` declares tool calling unsupported",
                target.model_id, target.connection_id
            ));
        }
        CapabilityState::Unknown => {
            return Some(format!(
                "`{}` on `{}` has tool calling unknown; an automatic role requires a model \
                 that declares tool calling supported",
                target.model_id, target.connection_id
            ));
        }
    }
    if !target.auth_mode.honoured_by(&target.protocol) {
        return Some(format!(
            "`{}` on `{}` cannot honour its auth mode",
            target.model_id, target.connection_id
        ));
    }
    if target.auth_mode == AuthMode::Bearer {
        let present = std::env::var(&target.api_key_env)
            .ok()
            .filter(|key| !key.trim().is_empty())
            .is_some();
        if !present {
            return Some(format!(
                "`{}` on `{}` has no credential ({})",
                target.model_id, target.connection_id, target.api_key_env
            ));
        }
    }
    None
}

/// A model's stated cost for automatic-role ranking, read from its `pricing` block.
///
/// Only facts the directory states are used: `inputPerMillion` and `outputPerMillion` in one
/// currency. A missing or unreadable rate is unknown, never zero, so a block that states only
/// one side is [`AutoCostTier::Unknown`] rather than a free model. `cachedInputPerMillion` is a
/// subset of input traffic and is not added again. Currencies are never converted.
#[derive(Clone, Debug, PartialEq)]
enum AutoCostTier {
    Known { currency: String, per_million: f64 },
    Unknown,
}

fn auto_cost_tier(model: &Value) -> AutoCostTier {
    let Some(pricing) = model.get("pricing").and_then(Value::as_object) else {
        return AutoCostTier::Unknown;
    };
    let Some(currency) = pricing
        .get("currency")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|currency| !currency.is_empty())
    else {
        return AutoCostTier::Unknown;
    };
    let rate = |key: &str| {
        pricing
            .get(key)
            .and_then(Value::as_f64)
            .filter(|amount| amount.is_finite() && *amount >= 0.0)
    };
    let (Some(input), Some(output)) = (rate("inputPerMillion"), rate("outputPerMillion")) else {
        return AutoCostTier::Unknown;
    };
    AutoCostTier::Known {
        currency: currency.to_string(),
        per_million: input + output,
    }
}

/// How well an eligible candidate matches the capabilities the directory declares.
///
/// Tool calling is the hard gate (already checked before ranking); the remaining declared
/// facts are a tie-break after the cost tier: among equally priced eligible models the one
/// that declares more supported capabilities wins. `Unknown` and `Unsupported` score nothing.
fn auto_capability_match(target: &ModelTarget) -> u8 {
    let mut score = 0u8;
    if target.capabilities.tool_calling == CapabilityState::Supported {
        score += 1;
    }
    if target.capabilities.thinking == CapabilityState::Supported {
        score += 1;
    }
    if target.capabilities.image_input == CapabilityState::Supported {
        score += 1;
    }
    if !target.declared_reasoning_efforts.is_empty() {
        score += 1;
    }
    score
}

/// The directory entry one `(connection, model)` pair names, for facts read beside the target.
fn document_model_entry<'a>(
    document: &'a Value,
    connection_id: &str,
    model_id: &str,
) -> Option<&'a Value> {
    document
        .get("connections")?
        .as_array()?
        .iter()
        .find(|connection| {
            connection.get("connectionId").and_then(Value::as_str) == Some(connection_id)
        })?
        .get("models")?
        .as_array()?
        .iter()
        .find(|model| model.get("id").and_then(Value::as_str) == Some(model_id))
}

/// One eligible candidate with the facts the automatic-role ranking compares.
struct AutoCandidate {
    document_index: usize,
    target: ModelTarget,
    cost: AutoCostTier,
    capability_match: u8,
}

/// The ranking key of one eligible candidate: stated price first (cheapest currency block
/// first, cheaper inside the same currency), then no price, then more declared capabilities,
/// then document order. `Unknown` cost sorts after `Known` because an unstated price is not
/// zero; currencies are ordered by first appearance because there is no exchange rate here.
fn auto_candidate_less(
    left: &AutoCandidate,
    right: &AutoCandidate,
    currencies: &[String],
) -> Ordering {
    let cost_key = |cost: &AutoCostTier| match cost {
        AutoCostTier::Known {
            currency,
            per_million,
        } => {
            let currency_group = currencies
                .iter()
                .position(|known| known == currency)
                .unwrap_or(currencies.len());
            (0u8, currency_group, *per_million)
        }
        AutoCostTier::Unknown => (1u8, 0usize, 0.0),
    };
    let left_cost = cost_key(&left.cost);
    let right_cost = cost_key(&right.cost);
    left_cost
        .0
        .cmp(&right_cost.0)
        .then_with(|| left_cost.1.cmp(&right_cost.1))
        .then_with(|| left_cost.2.total_cmp(&right_cost.2))
        .then_with(|| right.capability_match.cmp(&left.capability_match))
        .then_with(|| left.document_index.cmp(&right.document_index))
}

/// Picks the model an automatic fish-school role runs on from the committed connections
/// document and `assistantModelRef`.
///
/// Deterministic on purpose: `assistantModelRef` first when it is buildable. Otherwise the
/// eligible candidates are ranked by stated cost (`pricing.inputPerMillion +
/// pricing.outputPerMillion`; a known price beats unknown, cheaper beats dearer inside one
/// currency, currencies are never converted), then by declared capability match, then by
/// document order. A candidate is skipped when its protocol has no adapter, its endpoint is
/// unusable, it declares no context window, it does **not** declare tool calling supported
/// (`unsupported` and `unknown` are both refused for an automatic role), or its own connection
/// credential is unavailable. Nothing is guessed and no other connection's key is borrowed. The
/// returned choice records why it was selected and which earlier candidates were skipped so
/// the execution snapshot can keep that fact beside the model.
pub fn select_auto_role_model(
    document: &Value,
    role_kind: &str,
) -> Result<AutoModelChoice, String> {
    let mut candidates: Vec<(String, String)> = Vec::new();
    let mut primary: Option<(String, String)> = None;
    let mut push = |connection_id: String, model_id: String| {
        if connection_id.trim().is_empty() || model_id.trim().is_empty() {
            return;
        }
        let pair = (connection_id, model_id);
        if !candidates.contains(&pair) {
            candidates.push(pair);
        }
    };
    if let Some(reference) = document.get("assistantModelRef").and_then(Value::as_object) {
        let connection = reference
            .get("connectionId")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        let model = reference
            .get("modelId")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        if !connection.is_empty() && !model.is_empty() {
            primary = Some((connection.clone(), model.clone()));
        }
        push(connection, model);
    }
    for connection in document
        .get("connections")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
    {
        let connection_id = connection
            .get("connectionId")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        for model in connection
            .get("models")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
        {
            let model_id = model
                .get("id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            push(connection_id.clone(), model_id);
        }
    }
    let mut blockers: Vec<(usize, String)> = Vec::new();
    let mut eligible: Vec<AutoCandidate> = Vec::new();
    for (document_index, (connection_id, model_id)) in candidates.iter().enumerate() {
        match target_from_document(document, connection_id, model_id) {
            Ok(target) => {
                if let Some(blocker) = auto_candidate_blocker(&target) {
                    blockers.push((document_index, blocker));
                    continue;
                }
                let cost = document_model_entry(document, connection_id, model_id)
                    .map(auto_cost_tier)
                    .unwrap_or(AutoCostTier::Unknown);
                eligible.push(AutoCandidate {
                    document_index,
                    capability_match: auto_capability_match(&target),
                    target,
                    cost,
                });
            }
            Err(error) => blockers.push((
                document_index,
                format!("`{model_id}` on `{connection_id}`: {error}"),
            )),
        }
    }
    if eligible.is_empty() {
        let messages: Vec<String> = blockers.into_iter().map(|(_, blocker)| blocker).collect();
        if messages.is_empty() {
            return Err("the connections directory has no model listed".to_string());
        }
        return Err(format!(
            "no buildable model for the automatic `{role_kind}` role: {}",
            messages.join("; ")
        ));
    }
    let primary_is = |candidate: &AutoCandidate| {
        primary
            .as_ref()
            .is_some_and(|(primary_connection, primary_model)| {
                primary_connection == &candidate.target.connection_id
                    && primary_model == &candidate.target.model_id
            })
    };
    let chosen_position = match eligible.iter().position(primary_is) {
        Some(position) => position,
        None => {
            let mut currencies: Vec<String> = Vec::new();
            for candidate in &eligible {
                if let AutoCostTier::Known { currency, .. } = &candidate.cost {
                    if !currencies.contains(currency) {
                        currencies.push(currency.clone());
                    }
                }
            }
            eligible
                .iter()
                .enumerate()
                .min_by(|(_, left), (_, right)| auto_candidate_less(left, right, &currencies))
                .map(|(position, _)| position)
                .unwrap_or(0)
        }
    };
    let chosen = &eligible[chosen_position];
    let excluded_candidates: Vec<String> = blockers
        .into_iter()
        .filter(|(document_index, _)| *document_index < chosen.document_index)
        .map(|(_, blocker)| blocker)
        .collect();
    let is_primary = primary_is(chosen);
    let selection_reason = if is_primary {
        "selected the main model reference (`assistantModelRef`): tool calling is declared supported, its auth mode is honoured, and its credential is available".to_string()
    } else if primary.is_some() {
        format!(
            "selected the eligible fallback candidate by lowest cost tier, then capability match, then document order after excluding {} earlier candidate(s); tool calling is declared supported, its auth mode is honoured, and its credential is available",
            excluded_candidates.len()
        )
    } else {
        "selected the eligible candidate by lowest cost tier, then capability match, then document order (no `assistantModelRef` was declared): tool calling is declared supported, its auth mode is honoured, and its credential is available".to_string()
    };
    Ok(AutoModelChoice {
        protocol: chosen.target.protocol.clone(),
        connection_id: chosen.target.connection_id.clone(),
        model_id: chosen.target.model_id.clone(),
        selection_reason,
        excluded_candidates,
    })
}

/// Resolves one `(connection, model)` reference from a connections document.
///
/// Nothing is inferred: no protocol default, no discovery request, no window from a model name.
/// Every piece either exists in the document or the reference is refused with the reason.
pub fn target_from_document(
    document: &Value,
    connection_id: &str,
    model_id: &str,
) -> Result<ModelTarget, FactoryError> {
    let connections = document
        .get("connections")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let connection = connections
        .iter()
        .find(|connection| {
            connection.get("connectionId").and_then(Value::as_str) == Some(connection_id)
        })
        .ok_or_else(|| FactoryError::UnknownConnection {
            connection_id: connection_id.to_string(),
        })?;
    let protocol = connection
        .get("protocol")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    // One list, not two: the same set the panel offers and the launch path accepts.
    if !crate::config_service::SUPPORTED_PROTOCOLS.contains(&protocol.as_str()) {
        return Err(FactoryError::UnsupportedProtocol { protocol });
    }
    let base_url = connection
        .get("baseUrl")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if !(base_url.starts_with("https://") || base_url.starts_with("http://")) {
        return Err(FactoryError::BadBaseUrl {
            connection_id: connection_id.to_string(),
            base_url,
        });
    }
    let endpoint = endpoint_identity(&base_url);
    let model = connection
        .get("models")
        .and_then(Value::as_array)
        .and_then(|models| {
            models
                .iter()
                .find(|model| model.get("id").and_then(Value::as_str) == Some(model_id))
        })
        .ok_or_else(|| FactoryError::UnknownModel {
            connection_id: connection_id.to_string(),
            model_id: model_id.to_string(),
        })?;
    let facts = model.get("facts").cloned().unwrap_or(Value::Null);
    // The role declares what the connection document states — **partially** (AUTO-MODEL Task A):
    // a directory entry that names only the window is a role that can start, and the output
    // ceiling is then derived by the same rule the parent's own provider uses. Requiring both
    // numbers was what made a role unusable until somebody typed a second figure.
    let declared = pet_providers::DeclaredLimits {
        context_window: positive_from_fact(&facts, "contextWindow"),
        max_output_tokens: positive_from_fact(&facts, "maxOutputTokens"),
    };
    let limits = pet_providers::resolve(
        model_id,
        pet_providers::Declarations {
            product: declared,
            ..Default::default()
        },
    )
    .map_err(|error| FactoryError::UndeclaredLimits {
        model_id: model_id.to_string(),
        reason: error.to_string(),
    })?
    .limits;
    // The document's facts are the product's own declaration of this model, so they go in the
    // product slot: the same precedence rules the launch path uses, one implementation.
    let declared = pet_providers::DeclaredCapabilities {
        image_input: capability_from_fact(&facts, "imageInput"),
        tool_calling: capability_from_fact(&facts, "toolCalling"),
        thinking: capability_from_fact(&facts, "thinking"),
        reasoning_efforts: efforts_from_fact(&facts, "reasoningEfforts"),
    };
    let capabilities = pet_providers::resolve_capabilities(
        limits,
        pet_providers::DeclaredCapabilities::default(),
        declared,
        pet_providers::DeclaredCapabilities::default(),
    )
    .capabilities();
    Ok(ModelTarget {
        connection_id: connection_id.to_string(),
        model_id: model_id.to_string(),
        protocol,
        endpoint: endpoint.endpoint.clone(),
        endpoint_digest: endpoint.endpoint_digest.clone(),
        base_url,
        api_key_env: credential_env_name(connection_id),
        // 这一条连接自己说的认证方式（没有这个键 = `bearer`，与之前的每一份文档逐字同义）。
        // 读不懂的拼写拒绝，不回退：把 `nnoe` 读成 `bearer` 就是"用户说别发的凭据照发"。
        auth_mode: auth_mode_of_document(connection, connection_id)?,
        limits,
        capabilities,
        // 档位是**这一次运行的意图**，由 `main.rs` 从命令行给出并补上（`with_reasoning`）：
        // 目录文档说的是"这个模型是什么"，不是"这一轮想思考多深"。声明则属于文档，
        // 与窗口、能力读自同一份 facts。
        reasoning_effort: ReasoningEffort::Unspecified,
        declared_reasoning_efforts: efforts_from_fact(&facts, "reasoningEfforts")
            .unwrap_or_default(),
    })
}

/// Builds the provider one target names. The **only** place this build constructs an adapter
/// from a resolved target: `main.rs` resolves its own target from flags and calls this, and a
/// role child resolves one from the directory and calls the same function.
fn openai_chat_config(target: &ModelTarget) -> pet_providers::OpenAiCompatConfig {
    let mut config =
        pet_providers::OpenAiCompatConfig::new(&target.base_url, &target.model_id, target.limits)
            .with_capabilities(target.capabilities)
            // 档位：意图 + 模型声明。两者到了适配器里还要过方言那一关，
            // 缺一件就不写字段（见 `OpenAiCompatConfig::wire_effort`）。
            .with_reasoning_effort(target.reasoning_effort)
            .with_reasoning_efforts(target.declared_reasoning_efforts)
            // 认证方式是这一条连接的一句话，和上面几件一起进适配器；适配器据此决定
            // 读不读环境变量、写不写那个头。
            .with_auth_mode(target.auth_mode);
    config.api_key_env = target.api_key_env.clone();
    config
}

pub fn provider_for(target: &ModelTarget) -> Result<Arc<dyn Provider>, FactoryError> {
    // A connection that authenticates nothing has no key to look for: the absence of one is
    // the mode's own statement, not a gap. Every other mode needs one from **its own**
    // variable, and a mode no adapter for this protocol implements is refused here rather
    // than sending whatever the environment happens to hold. The judgement is
    // `AuthMode::honoured_by` — the same one the save-time validator and the launch path ask.
    if !target.auth_mode.honoured_by(&target.protocol) {
        return Err(FactoryError::UnsupportedAuthMode {
            protocol: target.protocol.clone(),
        });
    }
    if target.auth_mode == AuthMode::Bearer {
        let key_present = std::env::var(&target.api_key_env)
            .ok()
            .filter(|key| !key.trim().is_empty())
            .is_some();
        if !key_present {
            return Err(FactoryError::MissingCredential {
                env: target.api_key_env.clone(),
            });
        }
    }
    let provider: Arc<dyn Provider> = match target.protocol.as_str() {
        "openai_chat" => {
            let config = openai_chat_config(target);
            // One construction either way: `from_env` reads the variable only for `bearer`,
            // `without_key` is the local-engine path. Both go through the adapter's single
            // pairing rule, so a key can never travel with `none`.
            let built = match target.auth_mode {
                AuthMode::Bearer => pet_providers::OpenAiCompatProvider::from_env(config)
                    .ok_or_else(|| FactoryError::MissingCredential {
                        env: target.api_key_env.clone(),
                    })?,
                AuthMode::None => pet_providers::OpenAiCompatProvider::without_key(config)
                    .ok_or_else(|| FactoryError::Provider {
                        reason: "the Chat Completions adapter could not be built for this \
                                     connection (its HTTP client refused the request timeout)"
                            .to_string(),
                    })?,
            };
            Arc::new(built.with_request_refresh(pet_loop::refresh_application_request))
        }
        "anthropic_messages" => {
            let mut config = pet_providers::AnthropicConfig::new(
                &target.base_url,
                &target.model_id,
                target.limits,
            )
            .with_capabilities(target.capabilities);
            config.api_key_env = target.api_key_env.clone();
            Arc::new(
                pet_providers::AnthropicProvider::from_env(config)
                    .ok_or_else(|| FactoryError::MissingCredential {
                        env: target.api_key_env.clone(),
                    })?
                    .with_request_refresh(pet_loop::refresh_application_request),
            )
        }
        "gemini_generate_content" => {
            let mut config =
                pet_providers::GeminiConfig::new(&target.base_url, &target.model_id, target.limits)
                    .with_capabilities(target.capabilities);
            config.api_key_env = target.api_key_env.clone();
            Arc::new(
                pet_providers::GeminiProvider::from_env(config)
                    .ok_or_else(|| FactoryError::MissingCredential {
                        env: target.api_key_env.clone(),
                    })?
                    .with_request_refresh(pet_loop::refresh_application_request),
            )
        }
        "openai_responses" => {
            let mut config = pet_providers::ResponsesConfig::new(
                &target.base_url,
                &target.model_id,
                target.limits,
            )
            .with_capabilities(target.capabilities)
            .with_reasoning_effort(target.reasoning_effort)
            .with_reasoning_efforts(target.declared_reasoning_efforts)
            // 认证方式和 Chat Completions 那支同一个字段：`none` 不读环境变量、不写头。
            .with_auth_mode(target.auth_mode);
            // 声明了档位，就是声明了这个端点读 `reasoning.effort`：Responses 的方言默认是
            // `Unspecified`（一个 `reasoning` 对象都不写），不把它翻成 `EffortNoneSpelled`，
            // 档位在这个协议上永远发不出去 —— 一个发不出去的能力不是一个能力。
            //
            // 例外是产品明写过「这个模型不思考」（`Unsupported`）：那时声明与能力互相矛盾，
            // 而矛盾时听更保守的那一句，不去猜端点。
            if !target.declared_reasoning_efforts.is_empty()
                && target.capabilities.thinking != CapabilityState::Unsupported
            {
                config = config.with_thinking(pet_providers::ResponsesThinking::EffortNoneSpelled);
            }
            config.api_key_env = target.api_key_env.clone();
            let built =
                match target.auth_mode {
                    AuthMode::Bearer => pet_providers::ResponsesProvider::from_env(config)
                        .ok_or_else(|| FactoryError::MissingCredential {
                            env: target.api_key_env.clone(),
                        })?,
                    AuthMode::None => pet_providers::ResponsesProvider::without_key(config)
                        .ok_or_else(|| FactoryError::Provider {
                            reason: "the Responses adapter could not be built for this connection \
                                 (its HTTP client refused the request timeout)"
                                .to_string(),
                        })?,
                };
            Arc::new(built.with_request_refresh(pet_loop::refresh_application_request))
        }
        other => {
            return Err(FactoryError::UnsupportedProtocol {
                protocol: other.to_string(),
            });
        }
    };
    Ok(provider)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tasks::model::ExecSnapshot;
    use serde_json::json;

    fn document() -> Value {
        json!({
            "connections": [{
                "connectionId": "conn:work",
                "protocol": "openai_chat",
                "baseUrl": "http://127.0.0.1:9/v1",
                "models": [{
                    "id": "work-model",
                    "facts": {
                        "contextWindow": {"value": 32768, "source": "user"},
                        "maxOutputTokens": {"value": 4096, "source": "user"},
                        "imageInput": {"state": "unsupported", "source": "user"},
                        "toolCalling": {"state": "supported", "source": "user"},
                        "thinking": {"state": "unknown", "source": "absent"}
                    }
                }]
            }]
        })
    }

    #[test]
    fn a_target_reads_the_declared_levels_from_the_same_facts_and_defaults_to_none() {
        // 文档里没写 reasoningEfforts：默认空集合，任何档位都不会发出去。
        let quiet = target_from_document(&document(), "conn:work", "work-model").expect("target");
        assert!(
            quiet.declared_reasoning_efforts.is_empty(),
            "没声明的模型一个档位都不认"
        );
        assert_eq!(
            quiet.reasoning_effort,
            ReasoningEffort::Unspecified,
            "档位是那一次运行的意图，不是文档里的事实"
        );

        // 产品按模型声明了三档（`{"value": ["low","medium","high"]}`）：目录这条路径读得到，
        // 因为它读的是与窗口、能力同一份 facts。
        let mut document = document();
        document["connections"][0]["models"][0]["facts"]["reasoningEfforts"] =
            json!({"value": ["low", "high"], "source": "user"});
        let target = target_from_document(&document, "conn:work", "work-model").expect("target");
        assert_eq!(
            target.declared_reasoning_efforts,
            ReasoningEfforts {
                low: true,
                high: true,
                ..ReasoningEfforts::NONE
            }
        );

        // 读不懂的声明是「没声明」，不是猜一个：文档里没有的，这个函数不发明。
        document["connections"][0]["models"][0]["facts"]["reasoningEfforts"] =
            json!({"value": "banana"});
        let target = target_from_document(&document, "conn:work", "work-model").expect("target");
        assert!(target.declared_reasoning_efforts.is_empty());
    }

    #[test]
    fn a_target_is_read_from_the_document_and_nothing_is_inferred() {
        let target = target_from_document(&document(), "conn:work", "work-model").expect("target");
        assert_eq!(target.protocol, "openai_chat");
        assert_eq!(target.base_url, "http://127.0.0.1:9/v1");
        assert_eq!(
            target.limits,
            ModelLimits {
                context_window: 32768,
                max_output_tokens: 4096
            }
        );
        assert_eq!(
            target.capabilities.image_input,
            CapabilityState::Unsupported
        );
        assert_eq!(target.capabilities.tool_calling, CapabilityState::Supported);
        assert_eq!(
            target.capabilities.thinking,
            CapabilityState::Unknown,
            "未声明就是未知：它不能变成一个 false"
        );
        assert_eq!(target.api_key_env, credential_env_name("conn:work"));
    }

    #[test]
    fn the_credential_name_is_a_function_of_the_connection_only() {
        let name = credential_env_name("conn:work");
        assert_eq!(name, credential_env_name("conn:work"));
        assert_ne!(name, credential_env_name("conn:other"));
        assert!(name.starts_with("PET_HARNESS_CONN_KEY_"), "{name}");
        assert!(name.chars().all(|character| character.is_ascii_uppercase()
            || character.is_ascii_digit()
            || character == '_'));
    }

    /// 金标：产品侧（Python）钉的是**同一串字面量**
    /// （`tests/test_assistant_fish_provider.py::PINNED_ENV_NAMES`）。
    ///
    /// 两侧各钉一份的理由：这条名字是"产品把 key 放到哪个变量、Harness 从哪个变量读"的
    /// 唯一契约。只在一侧写 `assert_eq!(name, credential_env_name(...))` 是自证——两边
    /// 各自改了算法、各自都绿，真机上却是"没有 key"。字面量让任何一侧的改动都在两侧红。
    #[test]
    fn the_credential_name_matches_the_product_side_pins() {
        for (connection_id, expected) in [
            ("conn:main", "PET_HARNESS_CONN_KEY_52AA2EC74EC978A5"),
            ("conn:work", "PET_HARNESS_CONN_KEY_7918B98F7DE440F2"),
            ("conn:review", "PET_HARNESS_CONN_KEY_5DDF4597FE018F4F"),
        ] {
            assert_eq!(
                credential_env_name(connection_id),
                expected,
                "{connection_id}"
            );
        }
    }

    #[test]
    fn an_incomplete_reference_is_refused_with_the_reason() {
        let error = target_from_document(&document(), "conn:gone", "work-model").unwrap_err();
        assert!(
            matches!(error, FactoryError::UnknownConnection { .. }),
            "{error:?}"
        );
        let error = target_from_document(&document(), "conn:work", "gone").unwrap_err();
        assert!(
            matches!(error, FactoryError::UnknownModel { .. }),
            "{error:?}"
        );
    }

    /// AUTO-MODEL Task A: a role whose connection document states only the **window** starts.
    /// The ceiling is derived by the same rule the parent's provider uses, so a directory entry
    /// that names one number is no longer a role nobody can use.
    #[test]
    fn a_role_that_states_only_the_window_starts_with_a_derived_ceiling() {
        let mut window_only = document();
        window_only["connections"][0]["models"][0]["facts"]
            .as_object_mut()
            .expect("facts")
            .remove("maxOutputTokens");
        let target =
            target_from_document(&window_only, "conn:work", "work-model").expect("a role starts");
        assert_eq!(target.limits.context_window, 32_768);
        assert_eq!(
            target.limits.max_output_tokens,
            pet_providers::derived_output(32_768),
            "the ceiling is the documented conservative share, not a number someone typed"
        );
    }

    /// The window is still the one fact a role cannot do without: nothing can be derived from a
    /// window nobody stated, and guessing one is what this build refuses.
    #[test]
    fn a_role_with_no_window_is_still_refused_and_says_which_fact_is_missing() {
        let mut no_window = document();
        no_window["connections"][0]["models"][0]["facts"]
            .as_object_mut()
            .expect("facts")
            .remove("contextWindow");
        let error = target_from_document(&no_window, "conn:work", "work-model").unwrap_err();
        let FactoryError::UndeclaredLimits { reason, .. } = &error else {
            panic!("a role without a window must be refused: {error:?}");
        };
        assert!(reason.contains("context window"), "{reason}");
        assert!(
            !reason.contains("8192") && !reason.contains("8 192"),
            "the refusal must not offer a guessed window: {reason}"
        );
    }

    /// The refusal a role shows must ask for the **window** only. Telling someone to declare
    /// `maxOutputTokens` too would be asking them for a number this build decides (AUTO-MODEL
    /// Task A, review Minor).
    #[test]
    fn a_role_refusal_asks_for_the_window_and_not_for_a_ceiling() {
        let mut no_window = document();
        no_window["connections"][0]["models"][0]["facts"]
            .as_object_mut()
            .expect("facts")
            .remove("contextWindow");
        let error = target_from_document(&no_window, "conn:work", "work-model").unwrap_err();
        let message = error.to_string();
        assert!(message.contains("contextWindow"), "{message}");
        assert!(
            message.contains("maxOutputTokens ceiling is **not** something to supply"),
            "the refusal has to say the ceiling is decided here: {message}"
        );
        assert!(
            !message.contains("Declare contextWindow and maxOutputTokens"),
            "it must never ask for both: {message}"
        );
    }

    /// A declaration that contradicts itself stays refused: one answer is part of one window.
    #[test]
    fn a_role_whose_ceiling_exceeds_its_window_is_refused() {
        let mut broken = document();
        broken["connections"][0]["models"][0]["facts"]["maxOutputTokens"]["value"] = json!(65_536);
        let error = target_from_document(&broken, "conn:work", "work-model").unwrap_err();
        assert!(
            matches!(error, FactoryError::UndeclaredLimits { .. }),
            "{error:?}"
        );
    }

    fn snapshot(window: Option<u64>, output: Option<u64>, derived: bool) -> ExecSnapshot {
        ExecSnapshot {
            provider: "openai-compat".to_string(),
            role_id: Some("executor".to_string()),
            connection_id: Some("conn:work".to_string()),
            model_id: "work-model".to_string(),
            protocol: Some("openai_chat".to_string()),
            base_url: Some("http://127.0.0.1:9/v1".to_string()),
            context_window: window,
            max_output_tokens: output,
            output_derived: derived,
            auth_mode: None,
            facts: json!({}),
            selection_reason: None,
            excluded_candidates: Vec::new(),
        }
    }

    /// F3 resume keeps the frozen facts: a snapshot that states only a window gets the derived
    /// ceiling **from that window**, and a snapshot that recorded a derived ceiling keeps the
    /// number it ran with instead of re-deriving from today's directory.
    #[test]
    fn a_resumed_child_keeps_the_ceiling_its_snapshot_froze() {
        let window_only = target_from_snapshot(&snapshot(Some(200_000), None, false))
            .expect("a window is enough to resume");
        assert_eq!(window_only.limits.context_window, 200_000);
        assert_eq!(
            window_only.limits.max_output_tokens,
            pet_providers::derived_output(200_000)
        );

        let frozen_derived =
            target_from_snapshot(&snapshot(Some(200_000), Some(8_192), true)).expect("resume");
        assert_eq!(
            frozen_derived.limits.max_output_tokens, 8_192,
            "the row says what the child ran under; a resume does not reopen the question"
        );

        let stated =
            target_from_snapshot(&snapshot(Some(200_000), Some(64_000), false)).expect("resume");
        assert_eq!(
            stated.limits.max_output_tokens, 64_000,
            "a stated fact stays"
        );
    }

    /// AUTO-MODEL P2-1: a snapshot is a **frozen fact**, so a row that contradicts itself is
    /// refused here exactly as the launch path refuses the same contradiction
    /// (`pet_providers::resolve`). Before this the snapshot path fell through
    /// `DeclaredLimits::resolved`, which derives a ceiling from the window — so the same bad
    /// fact started on a fresh launch and "worked" on a resume, and the resume silently ran as
    /// a ceiling nobody declared.
    #[test]
    fn a_snapshot_whose_ceiling_exceeds_its_window_is_refused_not_derived() {
        for (window, output) in [(200_u64, 500_u64), (32_768, 65_536)] {
            let error = target_from_snapshot(&snapshot(Some(window), Some(output), false))
                .expect_err("a self-contradicting snapshot must not resume");
            let FactoryError::UndeclaredLimits { reason, .. } = &error else {
                panic!("a contradiction is named, not reported as some other fault: {error:?}");
            };
            assert!(reason.contains("contradicts"), "{reason}");
            assert!(
                reason.contains(&format!("maxOutputTokens ({output})"))
                    && reason.contains(&format!("context window ({window})")),
                "the refusal states both frozen numbers so the row can be read and fixed: {reason}"
            );
            assert!(
                !reason.contains("derived"),
                "the refusal does not offer a derived ceiling as the answer to a frozen fact: \
                 {reason}"
            );
        }
    }

    /// The other half of the same rule: a **legal** explicit ceiling survives the resume
    /// untouched, and one that exactly fills the window is not a contradiction (one answer is
    /// part of the window, so `output == window` is legal, as it is on the launch path).
    #[test]
    fn a_legal_explicit_ceiling_survives_the_resume() {
        let under = target_from_snapshot(&snapshot(Some(200), Some(150), false)).expect("resume");
        assert_eq!(
            under.limits,
            ModelLimits {
                context_window: 200,
                max_output_tokens: 150
            },
            "the snapshot's own number, not a derived one"
        );
        let exact = target_from_snapshot(&snapshot(Some(200), Some(200), false)).expect("resume");
        assert_eq!(exact.limits.max_output_tokens, 200);
    }

    /// Only a row written **before** a ceiling was recorded derives one, and it derives from
    /// that row's own window — the one case the frozen fact is silent about.
    #[test]
    fn an_older_snapshot_with_no_ceiling_derives_from_its_own_window() {
        let target = target_from_snapshot(&snapshot(Some(200), None, false)).expect("resume");
        assert_eq!(target.limits.context_window, 200);
        assert_eq!(
            target.limits.max_output_tokens,
            pet_providers::derived_output(200),
            "the old row says nothing about a ceiling, so this build's one derivation fills it"
        );
    }

    #[test]
    fn a_snapshot_without_a_window_cannot_be_resumed() {
        let error = target_from_snapshot(&snapshot(None, Some(8_192), false)).unwrap_err();
        assert!(
            matches!(error, FactoryError::UndeclaredLimits { .. }),
            "{error:?}"
        );
    }

    /// CACHE review P2-1: the endpoint enters the cache identity as a normalized string plus a
    /// digest, and each part of the normalization has a job.
    ///
    /// The four things that select a different cache at the provider (scheme, host, port, path)
    /// are all distinguished; the two cosmetic spellings that select the same one (host case, an
    /// explicit default port) are not. A normalization that got either half wrong would either
    /// merge two deployments or split one.
    #[test]
    fn an_endpoint_is_normalized_into_exactly_the_parts_that_select_a_cache() {
        let reference = endpoint_identity("https://api.example.test/v1");
        assert_eq!(reference.endpoint, "https://api.example.test/v1");
        assert!(reference.endpoint_digest.starts_with("sha256:"));
        assert_eq!(
            reference.endpoint_digest,
            endpoint_identity("HTTPS://API.Example.TEST:443/v1").endpoint_digest,
            "the scheme and host are case-insensitive and 443 is what https already means"
        );
        assert_eq!(
            endpoint_identity("HTTP://API.Example.TEST:80/v1").endpoint,
            "http://api.example.test/v1"
        );
        // Every one of these is a different deployment.
        for other in [
            "http://api.example.test/v1",                    // scheme
            "https://api2.example.test/v1",                  // host
            "https://api.example.test:8443/v1",              // port
            "https://api.example.test/v2",                   // path
            "https://api.example.test/v1/",                  // a trailing slash is a different path
            "https://api.example.test/openai/deployments/x", // a path with meaning
        ] {
            assert_ne!(
                reference.endpoint_digest,
                endpoint_identity(other).endpoint_digest,
                "{other} is not the same endpoint"
            );
        }
        // Same URL twice is the same identity: an append may never look like a rebuild.
        assert_eq!(
            reference,
            endpoint_identity("  https://api.example.test/v1  ")
        );
    }

    /// The published half of the identity must never carry a credential, while the query — which
    /// can carry one — still selects a cache domain through the digest.
    #[test]
    fn a_credential_in_a_url_never_reaches_the_endpoint_that_gets_published() {
        let secret = "https://user:pa55w0rd@api.example.test/v1?api-version=2024-01-01&key=sk-live-do-not-print";
        let identity = endpoint_identity(secret);
        assert_eq!(
            identity.endpoint, "https://api.example.test/v1",
            "userinfo is dropped, and the query is not part of the readable endpoint"
        );
        for forbidden in ["pa55w0rd", "sk-live", "key=", "api-version", "user:"] {
            assert!(
                !identity.endpoint.contains(forbidden),
                "{forbidden} reached the readable endpoint: {}",
                identity.endpoint
            );
            assert!(
                !identity.endpoint_digest.contains(forbidden),
                "{forbidden} reached the published digest: {}",
                identity.endpoint_digest
            );
        }
        // The query is a cache domain: a version rollover is a different endpoint…
        assert_ne!(
            identity.endpoint_digest,
            endpoint_identity("https://api.example.test/v1").endpoint_digest,
            "a versioned URL is a different deployment"
        );
        // …while the order of its parameters, which selects nothing, is not.
        assert_eq!(
            endpoint_identity("https://api.example.test/v1?b=2&a=1").endpoint_digest,
            endpoint_identity("https://api.example.test/v1?a=1&b=2").endpoint_digest
        );
        // Two different keys are two different domains, and neither is written out.
        assert_ne!(
            endpoint_identity("https://api.example.test/v1?key=one").endpoint_digest,
            endpoint_identity("https://api.example.test/v1?key=two").endpoint_digest
        );
    }

    /// A string this build cannot read as a URL is not silently merged with a readable one.
    #[test]
    fn an_unreadable_endpoint_is_still_told_apart() {
        let first = endpoint_identity("api.example.test/v1");
        assert_eq!(first.endpoint, "");
        assert_eq!(first, endpoint_identity("api.example.test/v1"));
        assert_ne!(
            first.endpoint_digest,
            endpoint_identity("other.test/v1").endpoint_digest
        );
        assert_ne!(
            first.endpoint_digest,
            endpoint_identity("https://api.example.test/v1").endpoint_digest,
            "an unparsed string is not the parsed endpoint"
        );
    }

    /// The target carries the two facts, from both entries: the directory and the frozen
    /// snapshot. One normalization, used by both, is what keeps a resume in the domain it ran in.
    #[test]
    fn a_target_carries_the_normalized_endpoint_from_whichever_entry_built_it() {
        let from_document =
            target_from_document(&document(), "conn:work", "work-model").expect("target");
        assert_eq!(from_document.endpoint, "http://127.0.0.1:9/v1");
        assert_eq!(
            from_document.endpoint_digest,
            endpoint_identity("http://127.0.0.1:9/v1").endpoint_digest
        );

        let from_snapshot =
            target_from_snapshot(&snapshot(Some(200_000), Some(8_192), false)).expect("resume");
        assert_eq!(from_snapshot.endpoint, "http://127.0.0.1:9/v1");
        assert_eq!(
            from_snapshot.endpoint_digest, from_document.endpoint_digest,
            "the same URL is one identity whichever entry resolved it"
        );
    }

    /// `authMode` is read from the connection itself — never from the endpoint looking local —
    /// and a spelling nobody knows is refused by name instead of being rounded to `bearer`.
    #[test]
    fn a_connection_states_how_it_authenticates() {
        let mut local = document();
        local["connections"][0]["authMode"] = json!("none");
        let target = target_from_document(&local, "conn:work", "work-model").expect("target");
        assert_eq!(target.auth_mode, AuthMode::None);

        // Absent is `bearer`: literally what every document saved before the field existed
        // meant, which is why it is not a guess.
        let quiet = target_from_document(&document(), "conn:work", "work-model").expect("target");
        assert_eq!(quiet.auth_mode, AuthMode::Bearer);

        // A loopback endpoint changes nothing on its own: the same host with no field is still
        // `bearer`, so nothing here is inferred from an address.
        let mut address_only = document();
        address_only["connections"][0]["baseUrl"] = json!("http://127.0.0.1:11434/v1");
        let target =
            target_from_document(&address_only, "conn:work", "work-model").expect("target");
        assert_eq!(
            target.auth_mode,
            AuthMode::Bearer,
            "a local address is not a statement about credentials"
        );

        let mut typo = document();
        typo["connections"][0]["authMode"] = json!("nnoe");
        let error = target_from_document(&typo, "conn:work", "work-model").expect_err("refused");
        let FactoryError::BadAuthMode { value, .. } = &error else {
            panic!("a mode nobody knows is refused by name: {error:?}");
        };
        assert_eq!(value, "nnoe");
        assert!(
            error.to_string().contains("bearer, none"),
            "the refusal names both spellings: {error}"
        );

        // The empty string is a **stated** value that names nothing: the validator refuses it
        // as `enum`, and this seam must not round it to `bearer` — that would make one input
        // valid on the way in and silently something else on the way out.
        let mut blank = document();
        blank["connections"][0]["authMode"] = json!("");
        let error = target_from_document(&blank, "conn:work", "work-model").expect_err("refused");
        assert!(
            matches!(&error, FactoryError::BadAuthMode { value, .. } if value.is_empty()),
            "a blanked field is refused, not read as the default: {error:?}"
        );
    }

    /// The same fact survives a resume: the snapshot states the mode the child ran under, and a
    /// row written before the field existed ran under `bearer` — the only mode there was.
    #[test]
    fn a_snapshot_carries_the_mode_the_child_ran_under() {
        let mut frozen = snapshot(Some(200_000), None, false);
        frozen.auth_mode = Some("none".to_string());
        assert_eq!(
            target_from_snapshot(&frozen).expect("resume").auth_mode,
            AuthMode::None
        );

        let older = snapshot(Some(200_000), None, false);
        assert_eq!(
            target_from_snapshot(&older).expect("resume").auth_mode,
            AuthMode::Bearer,
            "a row from before the field means the one mode that existed then"
        );

        let mut unreadable = snapshot(Some(200_000), None, false);
        unreadable.auth_mode = Some("oauth".to_string());
        let error = target_from_snapshot(&unreadable).expect_err("refused");
        assert!(
            matches!(error, FactoryError::BadAuthMode { .. }),
            "{error:?}"
        );

        // A frozen **empty** string is stated and unreadable, exactly as it is on the document
        // side: the two seams answer the same input the same way.
        let mut blank = snapshot(Some(200_000), None, false);
        blank.auth_mode = Some(String::new());
        let error = target_from_snapshot(&blank).expect_err("refused");
        assert!(
            matches!(&error, FactoryError::BadAuthMode { value, .. } if value.is_empty()),
            "a blank frozen mode is refused, not read as `bearer`: {error:?}"
        );
    }

    /// The freeze writes the **inverse** of what the resume reads, and the default writes
    /// nothing at all: a bearer child's row stays byte-identical to one from a build that never
    /// knew the field, which is the same promise the old rows get in the other direction.
    #[test]
    fn a_bearer_child_freezes_no_field_and_a_local_one_freezes_its_spelling() {
        let mut local = document();
        local["connections"][0]["authMode"] = json!("none");
        assert_eq!(
            frozen_auth_mode(&local["connections"][0]),
            Some("none".to_string())
        );
        // Absent, an explicit `bearer` and a nulled field are one statement, and it is the
        // default: none of them writes a key.
        assert_eq!(frozen_auth_mode(&document()["connections"][0]), None);
        let mut stated = document();
        stated["connections"][0]["authMode"] = json!("bearer");
        assert_eq!(frozen_auth_mode(&stated["connections"][0]), None);
        let mut cleared = document();
        cleared["connections"][0]["authMode"] = Value::Null;
        assert_eq!(frozen_auth_mode(&cleared["connections"][0]), None);

        // The row a bearer child lands is unchanged: the field is not there to read back.
        let mut frozen = snapshot(Some(200_000), None, false);
        frozen.auth_mode = frozen_auth_mode(&document()["connections"][0]);
        let row = serde_json::to_value(&frozen).expect("serialize");
        assert!(
            row.get("authMode").is_none(),
            "a bearer snapshot must not add the field: {row}"
        );
        // And a `none` child states it, so a resume cannot fall back to the default.
        let mut quiet = snapshot(Some(200_000), None, false);
        quiet.auth_mode = frozen_auth_mode(&local["connections"][0]);
        let row = serde_json::to_value(&quiet).expect("serialize");
        assert_eq!(row["authMode"], json!("none"), "{row}");
        assert_eq!(
            target_from_snapshot(&quiet).expect("resume").auth_mode,
            AuthMode::None
        );
        // An unreadable statement is frozen as written, so the resume refuses it by name
        // instead of the child silently becoming a bearer one.
        let mut broken = document();
        broken["connections"][0]["authMode"] = json!("nnoe");
        assert_eq!(
            frozen_auth_mode(&broken["connections"][0]),
            Some("nnoe".to_string())
        );
    }

    /// A `none` connection is built with no key at all on both OpenAI-shaped wires, and the
    /// two wires that have no such switch refuse it by name instead of sending whatever the
    /// environment holds.
    #[test]
    fn a_none_connection_needs_no_key_and_is_refused_on_other_wires() {
        let mut local = document();
        local["connections"][0]["authMode"] = json!("none");
        let target = target_from_document(&local, "conn:work", "work-model").expect("target");
        std::env::remove_var(&target.api_key_env);
        assert!(
            provider_for(&target).is_ok(),
            "the absence of a key is this mode's own statement"
        );

        // Responses is the second wire with the switch: same absence of a key, same success.
        let mut responses = target.clone();
        responses.protocol = "openai_responses".to_string();
        assert!(
            provider_for(&responses).is_ok(),
            "a `none` connection to a Responses endpoint builds without a key"
        );

        let mut other_wire = target.clone();
        let wire = "anthropic_messages";
        other_wire.protocol = wire.to_string();
        // `provider_for` hands back `Arc<dyn Provider>`, which is not `Debug`, so the refusal is
        // read by matching instead of by `expect_err`.
        let error = match provider_for(&other_wire) {
            Err(error) => error,
            Ok(_) => panic!("an anthropic wire must not be told to send no credentials"),
        };
        let FactoryError::UnsupportedAuthMode { protocol } = &error else {
            panic!("that wire has no such switch: {error}");
        };
        assert_eq!(protocol, wire);
        assert!(error.to_string().contains("openai_chat"), "{error}");
        assert!(error.to_string().contains("openai_responses"), "{error}");
    }

    #[test]
    fn a_deepseek_chat_connection_is_wired_to_the_thinking_type_dialect() {
        use pet_providers::openai::{
            request_body_for_test, sample_request, OpenAiCompatProvider, ReasoningDialect,
        };
        for (base_url, expected) in [
            (
                "https://api.deepseek.com/v1",
                ReasoningDialect::ThinkingType,
            ),
            ("http://127.0.0.1:9/v1", ReasoningDialect::OpenAiEffort),
            ("https://api.openai.com/v1", ReasoningDialect::OpenAiEffort),
            (
                "https://api.deepseek.com.evil.example/v1",
                ReasoningDialect::OpenAiEffort,
            ),
        ] {
            let mut document = document();
            document["connections"][0]["baseUrl"] = json!(base_url);
            let target =
                target_from_document(&document, "conn:work", "work-model").expect("target");
            let config = openai_chat_config(&target);
            assert_eq!(config.reasoning_dialect, expected, "{base_url}");
            let provider =
                OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
            let mut request = sample_request();
            request.reasoning_enabled = false;
            let body = request_body_for_test(&provider, &request);
            if expected == ReasoningDialect::ThinkingType {
                assert_eq!(
                    body["thinking"],
                    json!({"type": "disabled"}),
                    "{base_url}: {body:?}"
                );
                assert!(
                    body.get("reasoning_effort").is_none(),
                    "{base_url}: {body:?}"
                );
            } else {
                assert_eq!(
                    body["reasoning_effort"],
                    json!("none"),
                    "{base_url}: {body:?}"
                );
                assert!(body.get("thinking").is_none(), "{base_url}: {body:?}");
            }
        }
    }

    #[test]
    fn a_missing_key_is_not_a_fallback() {
        let target = target_from_document(&document(), "conn:work", "work-model").expect("target");
        // The parent's usual variable is set; the role's own is not.
        std::env::set_var("OPENAI_API_KEY", "parent-key-value");
        std::env::remove_var(&target.api_key_env);
        match provider_for(&target) {
            Err(FactoryError::MissingCredential { env }) => {
                assert_eq!(env, target.api_key_env)
            }
            Err(other) => panic!("a missing role key must be refused, got {other}"),
            Ok(_) => panic!("the parent's key was used for a role that has none"),
        }
        std::env::remove_var("OPENAI_API_KEY");
    }

    fn selection_document(tool_calling: &str) -> Value {
        json!({
            "assistantModelRef": {"connectionId": "conn:main", "modelId": "unknown-model"},
            "connections": [
                {
                    "connectionId": "conn:main",
                    "protocol": "openai_chat",
                    "baseUrl": "http://127.0.0.1:9/v1",
                    "authMode": "none",
                    "models": [
                        {"id": "unknown-model", "facts": {
                            "contextWindow": {"value": 32768},
                            "toolCalling": {"state": "unknown"}
                        }},
                        {"id": "unsupported-model", "facts": {
                            "contextWindow": {"value": 32768},
                            "toolCalling": {"state": "unsupported"}
                        }},
                        {"id": "missing-fact-model", "facts": {
                            "contextWindow": {"value": 32768}
                        }}
                    ]
                },
                {
                    "connectionId": "conn:work",
                    "protocol": "openai_chat",
                    "baseUrl": "http://127.0.0.1:9/v1",
                    "authMode": "none",
                    "models": [{"id": "work-model", "facts": {
                        "contextWindow": {"value": 32768},
                        "toolCalling": {"state": tool_calling}
                    }}]
                }
            ]
        })
    }

    /// Astra #4: an automatic role needs tool calling, and only `supported` qualifies.
    /// `Unknown` (including a missing fact) is not "probably fine".
    #[test]
    fn the_auto_selector_treats_unknown_tool_calling_as_ineligible() {
        let document = selection_document("supported");
        let unknown = target_from_document(&document, "conn:main", "unknown-model").unwrap();
        let unsupported =
            target_from_document(&document, "conn:main", "unsupported-model").unwrap();
        let missing = target_from_document(&document, "conn:main", "missing-fact-model").unwrap();
        let supported = target_from_document(&document, "conn:work", "work-model").unwrap();
        assert_eq!(unknown.capabilities.tool_calling, CapabilityState::Unknown);
        assert_eq!(missing.capabilities.tool_calling, CapabilityState::Unknown);
        assert_eq!(
            auto_candidate_blocker(&supported),
            None,
            "supported tool calling is the only eligible state"
        );
        let unknown_block = auto_candidate_blocker(&unknown).expect("unknown is refused");
        assert!(
            unknown_block.contains("tool calling unknown"),
            "{unknown_block}"
        );
        let missing_block = auto_candidate_blocker(&missing).expect("missing fact is refused");
        assert!(
            missing_block.contains("tool calling unknown"),
            "{missing_block}"
        );
        let unsupported_block =
            auto_candidate_blocker(&unsupported).expect("unsupported is refused");
        assert!(
            unsupported_block.contains("tool calling unsupported"),
            "{unsupported_block}"
        );

        let choice = select_auto_role_model(&document, "executor").expect("a fallback is picked");
        assert_eq!(choice.connection_id, "conn:work");
        assert_eq!(choice.model_id, "work-model");
        assert!(
            choice.selection_reason.contains("fallback"),
            "the reason names the fallback: {}",
            choice.selection_reason
        );
        assert_eq!(
            choice.excluded_candidates.len(),
            3,
            "{:?}",
            choice.excluded_candidates
        );
        assert!(
            choice
                .excluded_candidates
                .iter()
                .any(|row| row.contains("unknown-model") && row.contains("tool calling unknown")),
            "{:?}",
            choice.excluded_candidates
        );
        assert!(
            choice
                .excluded_candidates
                .iter()
                .any(|row| row.contains("unsupported-model") && row.contains("unsupported")),
            "{:?}",
            choice.excluded_candidates
        );
        assert!(
            choice
                .excluded_candidates
                .iter()
                .any(|row| row.contains("missing-fact-model")),
            "{:?}",
            choice.excluded_candidates
        );
    }

    #[test]
    fn the_auto_selector_records_the_main_reference_when_it_is_eligible() {
        let mut document = selection_document("supported");
        document["assistantModelRef"] =
            json!({"connectionId": "conn:work", "modelId": "work-model"});
        let choice = select_auto_role_model(&document, "planner").expect("main is eligible");
        assert_eq!(choice.connection_id, "conn:work");
        assert_eq!(choice.model_id, "work-model");
        assert!(
            choice.selection_reason.contains("assistantModelRef"),
            "{}",
            choice.selection_reason
        );
        assert!(choice.excluded_candidates.is_empty());
    }

    #[test]
    fn the_auto_selector_refuses_when_every_candidate_lacks_supported_tool_calling() {
        let document = selection_document("unknown");
        let error = select_auto_role_model(&document, "executor").expect_err("no eligible model");
        assert!(error.contains("tool calling unknown"), "{error}");
        assert!(error.contains("tool calling unsupported"), "{error}");
        assert!(error.contains("missing-fact-model"), "{error}");
        let document = selection_document("unsupported");
        let error = select_auto_role_model(&document, "executor").expect_err("no eligible model");
        assert!(
            error.contains("toolCalling") || error.contains("tool calling"),
            "{error}"
        );
        assert!(error.contains("work-model"), "{error}");
    }

    fn pricing(input: f64, output: f64) -> Value {
        json!({
            "currency": "CNY",
            "inputPerMillion": input,
            "outputPerMillion": output,
            "source": "test price list",
            "effectiveAt": "2026-11-20"
        })
    }

    fn priced_model(id: &str, price: Option<Value>, overrides: Value) -> Value {
        let mut facts = json!({
            "contextWindow": {"value": 32768},
            "toolCalling": {"state": "supported"}
        });
        if let Some(overrides) = overrides.as_object() {
            for (key, value) in overrides {
                facts[key] = value.clone();
            }
        }
        let mut model = json!({"id": id, "facts": facts});
        if let Some(price) = price {
            model["pricing"] = price;
        }
        model
    }

    fn priced_connection(models: Vec<Value>) -> Value {
        json!({
            "connectionId": "conn:work",
            "protocol": "openai_chat",
            "baseUrl": "http://127.0.0.1:9/v1",
            "authMode": "none",
            "models": models
        })
    }

    #[test]
    fn the_auto_selector_prefers_the_cheaper_eligible_fallback() {
        // Document order lists the dearer model first; the stated price decides instead.
        let document = json!({
            "assistantModelRef": {"connectionId": "conn:work", "modelId": "blocked-model"},
            "connections": [priced_connection(vec![
                priced_model(
                    "blocked-model",
                    Some(pricing(0.5, 0.5)),
                    json!({"toolCalling": {"state": "unknown"}})
                ),
                priced_model("dear-model", Some(pricing(10.0, 30.0)), json!({})),
                priced_model("cheap-model", Some(pricing(1.0, 2.0)), json!({})),
            ])]
        });
        let choice = select_auto_role_model(&document, "executor").expect("eligible fallback");
        assert_eq!(choice.model_id, "cheap-model");
        assert!(
            choice.selection_reason.contains("fallback"),
            "{}",
            choice.selection_reason
        );
        assert_eq!(
            choice.excluded_candidates.len(),
            1,
            "{:?}",
            choice.excluded_candidates
        );
        assert!(choice.excluded_candidates[0].contains("blocked-model"));
    }

    #[test]
    fn the_auto_selector_keeps_the_main_reference_ahead_of_a_cheaper_model() {
        // The explicit/main reference keeps its priority even when a later candidate is cheaper.
        let model = |id: &str, price: Value| {
            json!({
                "id": id,
                "facts": {
                    "contextWindow": {"value": 32768},
                    "toolCalling": {"state": "supported"}
                },
                "pricing": price
            })
        };
        let document = json!({
            "assistantModelRef": {"connectionId": "conn:work", "modelId": "main-model"},
            "connections": [priced_connection(vec![
                model("main-model", pricing(10.0, 30.0)),
                model("cheap-model", pricing(1.0, 2.0)),
            ])]
        });
        let choice = select_auto_role_model(&document, "planner").expect("main is eligible");
        assert_eq!(choice.model_id, "main-model");
        assert!(
            choice.selection_reason.contains("assistantModelRef"),
            "{}",
            choice.selection_reason
        );
        assert!(choice.excluded_candidates.is_empty());
    }

    #[test]
    fn unknown_or_partial_pricing_is_not_treated_as_free() {
        let document = json!({
            "connections": [priced_connection(vec![
                priced_model(
                    "partial-model",
                    Some(json!({
                        "currency": "CNY",
                        "inputPerMillion": 0.1,
                        "source": "test",
                        "effectiveAt": "2026-11-20"
                    })),
                    json!({})
                ),
                priced_model("unpriced-model", None, json!({})),
                priced_model("priced-model", Some(pricing(1.0, 2.0)), json!({})),
            ])]
        });
        let choice = select_auto_role_model(&document, "reviewer").expect("ranked candidate");
        assert_eq!(choice.model_id, "priced-model");

        // With no stated price anywhere the document order stays the deterministic tie-break.
        let unpriced = json!({
            "connections": [priced_connection(vec![
                priced_model("first-model", None, json!({})),
                priced_model("second-model", None, json!({})),
            ])]
        });
        let choice = select_auto_role_model(&unpriced, "reviewer").expect("document order");
        assert_eq!(choice.model_id, "first-model");
    }

    #[test]
    fn equal_cost_candidates_prefer_the_higher_capability_match() {
        let document = json!({
            "connections": [priced_connection(vec![
                priced_model("basic-model", Some(pricing(1.0, 2.0)), json!({})),
                priced_model(
                    "capable-model",
                    Some(pricing(1.0, 2.0)),
                    json!({
                        "thinking": {"state": "supported"},
                        "imageInput": {"state": "supported"},
                        "reasoningEfforts": {"value": ["low", "high"]}
                    })
                ),
            ])]
        });
        let choice = select_auto_role_model(&document, "planner").expect("capable candidate");
        assert_eq!(choice.model_id, "capable-model");
    }

    #[test]
    fn an_execution_snapshot_keeps_selection_reason_and_old_rows_stay_readable() {
        let mut chosen = snapshot(Some(200_000), Some(8_192), false);
        chosen.selection_reason = Some("selected the first eligible fallback candidate".into());
        chosen.excluded_candidates =
            vec!["`main-model` on `conn:main` has tool calling unknown".to_string()];
        let written = serde_json::to_value(&chosen).expect("snapshot serializes");
        assert_eq!(written["selectionReason"], json!(chosen.selection_reason));
        assert_eq!(
            written["excludedCandidates"][0],
            json!("`main-model` on `conn:main` has tool calling unknown")
        );
        let read: ExecSnapshot = serde_json::from_value(written).expect("readable");
        assert_eq!(read.selection_reason, chosen.selection_reason);
        assert_eq!(read.excluded_candidates, chosen.excluded_candidates);

        // An older row written before the selection fields existed still reads, and a
        // snapshot without a selection writes no selection keys at all.
        let older = serde_json::to_value(snapshot(Some(200_000), Some(8_192), false))
            .expect("snapshot serializes");
        assert!(older.get("selectionReason").is_none());
        assert!(older.get("excludedCandidates").is_none());
        let read: ExecSnapshot = serde_json::from_value(older).expect("old row readable");
        assert_eq!(read.selection_reason, None);
        assert!(read.excluded_candidates.is_empty());
        assert!(read.is_executable());
    }
}
