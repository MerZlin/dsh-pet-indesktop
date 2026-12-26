//! What the host product tells this process about itself at launch (B10/B11).
//!
//! The product's switches already reach the Harness through one declared channel — an
//! environment variable read once at construction, whose absence means "nothing was declared"
//! and whose *unreadable* content fails closed (`PET_HARNESS_DISABLED_CAPABILITIES`,
//! `pet-permission`'s `DISABLED_CAPABILITIES_ENV`). This module is the same shape for the two
//! capabilities that need a backend the product owns rather than a switch:
//!
//! ```text
//! PET_HARNESS_HOST_TOOLS = {
//!   "webSearch": {"backend": "tavily", "endpoint": "https://api.tavily.com/search",
//!                 "apiKeyEnv": "PET_WEB_SEARCH_API_KEY", "maxResults": 5},
//!   "skills":    {"roots": ["C:/Users/me/.agents/skills"], "disabled": ["noisy-skill"]}
//! }
//! ```
//!
//! The same field also carries the other kind of search backend — one this build does not
//! implement, searched by the host itself (W11-WEBBRIDGE):
//!
//! ```text
//!   "webSearch": {"backend": "baidu", "via": "host",
//!                 "hostCommand": ["C:/…/python.exe", "…/host_services.py", "--serve-stdio"],
//!                 "maxResults": 5, "timeoutMs": 20000, "fallback": true}
//! ```
//!
//! Five rules, because each one is a way this goes wrong:
//!
//! * **A key is named, never carried.** `apiKeyEnv` is the *name* of a variable; the product puts
//!   the value in the child process environment (exactly how `--api-key-env` works for the
//!   provider). A declaration may be echoed in a diagnostic, so it must not be a secret.
//! * **Unusable means absent.** A declaration that cannot be read, names a backend this build
//!   cannot speak, points at a plain-http public endpoint, or names a key variable that is empty
//!   produces **no search tool** and a recorded reason. The alternative — a tool that is always
//!   there and always fails — is what "the settings claim a capability the tool table does not
//!   have" looked like from the user's side.
//! * **`via` decides who searches.** A results-page engine (`baidu`, `bing`, `duckduckgo`) is
//!   only reachable with `via: "host"`; without it the refusal is the one this build has always
//!   given, word for word. Accepting those names because the engine is now reachable would
//!   silently upgrade an old declaration into a scraping call.
//! * **Silence is not a problem.** No variable (the default deployment) declares nothing and
//!   records nothing: every existing install keeps byte-identical behaviour.
//! * **One channel, not two.** Web search and skill roots travel together because they are the
//!   same fact — "what the host has that the Harness cannot know by itself" — and a second
//!   variable would be a second thing to forget.

use std::path::PathBuf;
use std::sync::Arc;

use serde_json::Value;

use crate::recall::RecallSource;
use crate::skills::{SkillState, SkillsConfig};
use crate::web::{
    FetchFallback, SearchBackend, SearchBackendKind, HOST_FETCH_TIMEOUT_MS,
    HOST_SEARCH_TIMEOUT_MIN_MS, HOST_SEARCH_TIMEOUT_MS, WEB_SEARCH_MAX_RESULTS,
};
use crate::ReadLimits;

/// The launch declaration variable. The product writes it into the child environment; nothing
/// else in this build sets it.
pub const HOST_TOOLS_ENV: &str = "PET_HARNESS_HOST_TOOLS";

/// The engines this build can only reach **through the host process**: the three the product
/// implements by reading a results page (`pet/chat/web_search.py`).
///
/// They are not in [`crate::web::SearchBackendKind`] and never will be: a scraper written here
/// would be a second parser for a page that changes, and the copy that drifts is the one that
/// silently starts returning nothing. What changed (W11-WEBBRIDGE) is that the tool is no longer
/// *absent* for these engines — the host declares the helper command that runs **its own**
/// parser, and the name of the engine the user chose travels with the query.
///
/// The list is a set of names, not a policy: only a declaration carrying `via: "host"` may use
/// one of them (see [`parse_web_search`]). Without that field the refusal is the one this build
/// has always given — verbatim — so an old declaration can never be silently upgraded into a
/// scraping call.
pub const HOST_SEARCH_ENGINES: &[&str] = &["baidu", "bing", "duckduckgo"];

/// The search backend the host declared, or why it is unusable.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct HostTools {
    pub web_search: Option<SearchSource>,
    pub web_search_problem: Option<String>,
    /// An optional second reader for pages this machine could not read. Default off; declared
    /// under `fetchFallback` in the same object, through the same channel.
    pub fetch_fallback: Option<FetchFallback>,
    pub fetch_fallback_problem: Option<String>,
    /// Extra skill roots (with their provenance) plus the skills the host's own record has
    /// switched off.
    pub skills_roots: Vec<crate::skills::SkillRoot>,
    pub skills_disabled: Vec<String>,
    /// The file the host's own record of those switches lives in, when it declared one
    /// (`skills.stateFile`). It is the one home of "is this skill switched on": the host's settings
    /// page writes it, and the skill tools read *and* write it, so the page and the model cannot
    /// disagree about a switch. Absent is the older deployment: the switch is whatever the branch
    /// log's last `skill.update` answer said.
    pub skills_state_file: Option<PathBuf>,
    pub skills_problem: Option<String>,
    /// The MCP servers the host declared (W15-D4). Kept as the raw section so exactly one
    /// parser reads it (`pet_tools::mcp::parse_documents`): a second reader here would be a
    /// second spelling of `serverId`, `transport` and `enabled`.
    pub mcp: Option<Value>,
    /// Why the MCP section could not be read at all. Per-server problems are reported by the
    /// parser; this one is about the section itself.
    pub mcp_problem: Option<String>,
    /// The document backends the host declared (`documentWorker`, W14-D3), in declaration order:
    /// a helper process that reads long documents outside this one, so a deadline or a cancel
    /// can actually stop it.
    ///
    /// Empty is the default and the old behaviour: the readers this crate already has run
    /// in-process. Declaring one is how the product adds page rendering and OCR (its QtPdf +
    /// RapidOCR worker) without this build growing a second PDF engine. The tool takes the
    /// first worker that claims the format ([`HostTools::workers_for`]), so declaration order
    /// is the precedence.
    pub document_workers: Vec<crate::doc_worker::DocumentWorker>,
    /// Why a declared document worker was not taken. Reported, never silent: a broken
    /// declaration that removed the capability without saying so would look like "this file
    /// cannot be read".
    pub document_worker_problem: Option<String>,
    /// The ceilings the host declared for one `fs.read` answer (`readLimits`), in the same
    /// object as every other capability switch.
    ///
    /// `None` is "this deployment did not move them": the tool's own defaults then apply. It is
    /// `Option` rather than a filled-in struct so "the host said nothing" and "the host said the
    /// default numbers" stay distinguishable — a declaration that only repeats the default is
    /// not the same statement as silence, and `is_empty` depends on the difference.
    pub read_limits: Option<ReadLimits>,
    /// Why a declared `readLimits` was not taken, or why part of it was narrowed.
    pub read_limits_problem: Option<String>,
}

/// Where a search actually runs. Two variants, because they are two different wires and a
/// single struct would have to carry the union of both field sets (endpoint **or** command),
/// which is exactly the shape that lets a half-declared backend look complete.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SearchSource {
    /// A JSON API this build speaks itself.
    Api(SearchBackend),
    /// An engine this build cannot speak, searched by the host's own implementation.
    Host(HostSearch),
}

/// A host-served search: the engine name the user chose plus the command that runs it.
///
/// The command is the **host's** choice, not the model's: the host already owns this process's
/// argv, environment and store root, so naming a helper is not a new privilege — and it is the
/// only way "the default engine really works" can be true without a second scraper in Rust.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HostSearch {
    /// The engine the user picked in settings. It travels with the query so the host searches
    /// the engine the user chose — never a different one by implication.
    pub engine: String,
    /// argv of the helper; `argv[0]` is the program (absolute, or resolvable through `PATH`).
    pub command: Vec<String>,
    pub max_results: usize,
    /// The helper's own deadline, below the tool's so a hung child is the helper's answer and
    /// not the tool's timeout.
    pub timeout_ms: u64,
    /// Whether the host may fall back to its own spare engine when the chosen one is blocked.
    /// Declared by the host (it is a user-explicable policy), and the engine that actually
    /// answered is reported either way.
    pub fallback: bool,
}

impl HostSearch {
    pub fn engine(&self) -> &str {
        &self.engine
    }
}

impl HostTools {
    /// Reads the declaration. `None` and a blank string are the default deployment.
    pub fn parse(raw: Option<&str>) -> HostTools {
        let Some(text) = raw.map(str::trim).filter(|text| !text.is_empty()) else {
            return HostTools::default();
        };
        let value: Value = match serde_json::from_str(text) {
            Ok(value) => value,
            Err(error) => {
                let reason = format!(
                    "{HOST_TOOLS_ENV} is not JSON ({error}), so nothing it says can be trusted: no \
                     search backend and no extra skill roots were taken from it"
                );
                return HostTools {
                    web_search: None,
                    web_search_problem: Some(reason.clone()),
                    fetch_fallback: None,
                    fetch_fallback_problem: None,
                    skills_roots: Vec::new(),
                    skills_disabled: Vec::new(),
                    skills_state_file: None,
                    skills_problem: Some(reason.clone()),
                    mcp: None,
                    mcp_problem: Some(reason.clone()),
                    document_workers: Vec::new(),
                    document_worker_problem: Some(reason),
                    read_limits: None,
                    read_limits_problem: None,
                };
            }
        };
        if !value.is_object() {
            let reason = format!(
                "{HOST_TOOLS_ENV} must be a JSON object with `webSearch` and/or `skills`; got {}",
                match &value {
                    Value::Array(_) => "an array",
                    Value::String(_) => "a string",
                    Value::Number(_) => "a number",
                    Value::Bool(_) => "a boolean",
                    Value::Null => "null",
                    Value::Object(_) => "an object",
                }
            );
            return HostTools {
                web_search: None,
                web_search_problem: Some(reason.clone()),
                fetch_fallback: None,
                fetch_fallback_problem: None,
                skills_roots: Vec::new(),
                skills_disabled: Vec::new(),
                skills_state_file: None,
                skills_problem: Some(reason.clone()),
                mcp: None,
                mcp_problem: Some(reason.clone()),
                document_workers: Vec::new(),
                document_worker_problem: Some(reason),
                read_limits: None,
                read_limits_problem: None,
            };
        }
        let (web_search, web_search_problem) = parse_web_search(value.get("webSearch"));
        let (fetch_fallback, fetch_fallback_problem) =
            parse_fetch_fallback(value.get("fetchFallback"));
        let (skills_roots, skills_disabled, skills_problem, skills_state_file) =
            parse_skills(value.get("skills"));
        let (document_workers, document_worker_problem) =
            parse_document_workers(value.get("documentWorker"));
        let (mcp, mcp_problem) = parse_mcp_section(value.get("mcp"));
        let (read_limits, read_limits_problem) = parse_read_limits(value.get("readLimits"));
        HostTools {
            web_search,
            web_search_problem,
            fetch_fallback,
            fetch_fallback_problem,
            skills_roots,
            skills_disabled,
            skills_state_file,
            skills_problem,
            mcp,
            mcp_problem,
            document_workers,
            document_worker_problem,
            read_limits,
            read_limits_problem,
        }
    }

    /// The workers that claim one format, in declaration order.
    pub fn workers_for(&self, format: &str) -> Vec<crate::doc_worker::DocumentWorker> {
        self.document_workers
            .iter()
            .filter(|worker| worker.handles(format))
            .cloned()
            .collect()
    }

    pub fn is_empty(&self) -> bool {
        self.web_search.is_none()
            && self.web_search_problem.is_none()
            && self.fetch_fallback.is_none()
            && self.fetch_fallback_problem.is_none()
            && self.skills_roots.is_empty()
            && self.skills_disabled.is_empty()
            && self.skills_state_file.is_none()
            && self.skills_problem.is_none()
            && self.mcp.is_none()
            && self.mcp_problem.is_none()
            && self.document_workers.is_empty()
            && self.document_worker_problem.is_none()
            && self.read_limits.is_none()
            && self.read_limits_problem.is_none()
    }
}

/// The `readLimits` section: `{ "maxChars": N, "maxTokens": N }`, both optional, both bounded.
///
/// Why this lives in the launch declaration at all: the two numbers decide how much of the window
/// one read may spend, which is a deployment's policy and not a tool's opinion — a host serving a
/// small-window model has to be able to narrow them, and one serving a large-window model may want
/// more. It travels on the channel every other switch already uses, so there is no second
/// configuration surface to keep in step.
///
/// A value this build cannot honour drops the **whole** section rather than half of it: taking
/// `maxChars` and ignoring `maxTokens` would leave the host believing it had set two ceilings when
/// the answer was still being cut at a number nobody chose. Above the widest pair a ceiling could
/// not be the one that arrives first (see [`ReadLimits::WIDEST`]), which is a limit that never
/// fires — a lie in a declaration, so it is refused rather than accepted and quietly ignored.
fn parse_read_limits(section: Option<&Value>) -> (Option<ReadLimits>, Option<String>) {
    let Some(section) = section else {
        return (None, None);
    };
    if section.is_null() {
        return (None, None);
    }
    let Some(object) = section.as_object() else {
        return (
            None,
            Some(format!(
                "readLimits must be an object: {{maxChars, maxTokens}}; got {section}. No ceiling \
                 was taken from it"
            )),
        );
    };
    let defaults = ReadLimits::default();
    let widest = ReadLimits::WIDEST;
    let mut limits = defaults;
    let mut problems: Vec<String> = Vec::new();
    // One row per declared ceiling: the field, the slot it fills, the default it falls back to,
    // and the range it has to be in. A table rather than two near-identical blocks, because the
    // rule is the same rule and two copies of it would eventually disagree.
    for (field, slot, default, floor, cap) in [
        (
            "maxChars",
            &mut limits.max_chars,
            defaults.max_chars,
            crate::MIN_READ_MAX_CHARS,
            widest.max_chars,
        ),
        (
            "maxTokens",
            &mut limits.max_tokens,
            defaults.max_tokens,
            crate::MIN_READ_MAX_TOKENS,
            widest.max_tokens,
        ),
    ] {
        let Some(value) = object.get(field) else {
            continue;
        };
        match value.as_u64() {
            Some(declared) if (floor..=cap).contains(&declared) => *slot = declared,
            Some(declared) => problems.push(format!(
                "readLimits.{field} is {declared}, outside {floor}..={cap}: a ceiling below that \
                 cannot hold one numbered line, and one above it could never be the ceiling that \
                 arrives first — the default ({default}) was kept for it"
            )),
            None => problems.push(format!(
                "readLimits.{field} must be an integer; got {value}. The default ({default}) was \
                 kept for it"
            )),
        }
    }
    if !object
        .keys()
        .all(|key| matches!(key.as_str(), "maxChars" | "maxTokens"))
    {
        problems.push(
            "readLimits names a field this build does not read: the ceilings are `maxChars` and \
             `maxTokens`"
                .to_string(),
        );
    }
    let problem = if problems.is_empty() {
        None
    } else {
        Some(problems.join("; "))
    };
    (Some(limits), problem)
}

/// The document backends, in declaration order.
///
/// One section, one worker, or a list under `backends` — the two shapes exist because the
/// product declares exactly one (its QtPdf/RapidOCR helper) while `pet-harness` appends its own
/// text-layer worker; the tool takes the first worker that claims the format, so order is the
/// precedence and it is visible in the answer (`worker.backend`).
///
/// A section this build cannot read produces **no** workers and one reason. It does not produce
/// a worker that always fails: the in-process readers still run, and the answer says why the
/// worker was not used.
fn parse_document_workers(
    section: Option<&Value>,
) -> (Vec<crate::doc_worker::DocumentWorker>, Option<String>) {
    let Some(section) = section else {
        return (Vec::new(), None);
    };
    if section.is_null() {
        return (Vec::new(), None);
    }
    let mut workers = Vec::new();
    let mut problems: Vec<String> = Vec::new();
    match section {
        Value::Array(items) => {
            for (index, item) in items.iter().enumerate() {
                match crate::doc_worker::DocumentWorker::parse(item) {
                    Ok(worker) => workers.push(worker),
                    Err(reason) => problems.push(format!("documentWorker[{index}]: {reason}")),
                }
            }
        }
        Value::Object(_) => match crate::doc_worker::DocumentWorker::parse(section) {
            Ok(worker) => workers.push(worker),
            Err(reason) => problems.push(reason),
        },
        other => problems.push(format!(
            "documentWorker must be an object or an array of objects; got {other}"
        )),
    }
    let problem = if problems.is_empty() {
        None
    } else {
        Some(problems.join("; "))
    };
    (workers, problem)
}

fn parse_web_search(section: Option<&Value>) -> (Option<SearchSource>, Option<String>) {
    let Some(section) = section else {
        return (None, None);
    };
    if section.is_null() {
        return (None, None);
    }
    let Some(object) = section.as_object() else {
        return (
            None,
            Some(
                "webSearch must be an object: {backend, endpoint, apiKeyEnv?, maxResults?}"
                    .to_string(),
            ),
        );
    };
    let backend_name = object
        .get("backend")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if backend_name.is_empty() {
        return (
            None,
            Some("webSearch names no backend; nothing to search with".to_string()),
        );
    }
    // Which wire this declaration is for. Absent means "the JSON API kind" — every declaration
    // written before this build said that by not saying anything, and they must keep meaning it.
    let via = object.get("via").and_then(Value::as_str).map(str::trim);
    match via {
        None => {
            let Some(kind) = SearchBackendKind::parse(backend_name) else {
                return (
                    None,
                    Some(format!(
                        "webSearch names the backend {backend_name:?}, which this build cannot speak. It \
                         speaks {}: backends that answer JSON with a contract. A results page that has \
                         to be scraped is not offered, because it would silently start returning \
                         nothing the day the page changes",
                        SearchBackendKind::supported().join(", ")
                    )),
                );
            };
            parse_api_backend(object, kind)
        }
        Some("host") => parse_host_backend(object, backend_name),
        Some(other) => (
            None,
            Some(format!(
                "webSearch.via is {other:?}, which this build does not know. It knows `host` (the \
                 host's own implementation searches) and, when `via` is absent, the JSON backends \
                 that answer with a contract ({})",
                SearchBackendKind::supported().join(", ")
            )),
        ),
    }
}

/// The JSON-API declaration this build speaks itself: `endpoint` + an optional key variable.
fn parse_api_backend(
    object: &serde_json::Map<String, Value>,
    kind: SearchBackendKind,
) -> (Option<SearchSource>, Option<String>) {
    let endpoint = object
        .get("endpoint")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if endpoint.is_empty() {
        return (
            None,
            Some(format!(
                "webSearch names the {kind} backend but no endpoint; there is nowhere to send the \
                 query"
            )),
        );
    }
    let api_key_env = object
        .get("apiKeyEnv")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|name| !name.is_empty())
        .map(str::to_string);
    let max_results = match object.get("maxResults") {
        None | Some(Value::Null) => 5usize,
        Some(value) => match value.as_u64() {
            Some(number) if number >= 1 && number as usize <= WEB_SEARCH_MAX_RESULTS => {
                number as usize
            }
            _ => {
                return (
                    None,
                    Some(format!(
                        "webSearch.maxResults must be 1..={WEB_SEARCH_MAX_RESULTS}; got {value}. \
                         A limit outside that range is a declaration this build cannot honour"
                    )),
                )
            }
        },
    };
    if kind.needs_key() && api_key_env.is_none() {
        return (
            None,
            Some(format!(
                "webSearch uses the {kind} backend, which needs an API key, but names no apiKeyEnv. \
                 The declaration names the *variable*, never the key"
            )),
        );
    }
    let backend = SearchBackend {
        kind,
        endpoint,
        api_key_env,
        max_results,
    };
    if let Err(reason) = validate_backend(&backend) {
        return (None, Some(reason));
    }
    (Some(SearchSource::Api(backend)), None)
}

/// A host-served declaration: an engine this build cannot speak, plus the command that runs
/// the host's own implementation of it.
///
/// Only reachable with `via: "host"` — a declaration that merely *names* `baidu` still gets the
/// refusal it always got, so nothing that was written before this build becomes a scraping call
/// by being read by it.
fn parse_host_backend(
    object: &serde_json::Map<String, Value>,
    backend_name: &str,
) -> (Option<SearchSource>, Option<String>) {
    let engine = backend_name.trim().to_ascii_lowercase();
    if !HOST_SEARCH_ENGINES.contains(&engine.as_str()) {
        if SearchBackendKind::parse(&engine).is_some() {
            return (
                None,
                Some(format!(
                    "webSearch says via:\"host\" for the backend {backend_name:?}. That backend \
                     answers JSON with a contract, and this build calls it itself — declaring it \
                     as a host job would replace a working path with a second implementation. \
                     Host-served backends are the ones this build cannot speak: {}",
                    HOST_SEARCH_ENGINES.join(", ")
                )),
            );
        }
        return (
            None,
            Some(format!(
                "webSearch says via:\"host\" for the backend {backend_name:?}, which this build \
                 cannot serve that way either. A host-served backend is one of {}",
                HOST_SEARCH_ENGINES.join(", ")
            )),
        );
    }
    if object.get("apiKeyEnv").is_some() {
        return (
            None,
            Some(format!(
                "webSearch says via:\"host\" for {engine}, and also names an apiKeyEnv. A \
                 results-page engine needs no key: sending one to a process that cannot use it \
                 is a secret handed over for nothing"
            )),
        );
    }
    if object.get("endpoint").is_some() {
        return (
            None,
            Some(format!(
                "webSearch says via:\"host\" for {engine}, and also names an endpoint. The host \
                 owns the address of its own engine; an endpoint here would be a second, unread \
                 copy of that fact"
            )),
        );
    }
    let command: Vec<String> = match object.get("hostCommand") {
        Some(Value::Array(items)) => {
            let mut argv = Vec::with_capacity(items.len());
            for (index, item) in items.iter().enumerate() {
                let Some(text) = item.as_str().map(str::trim).filter(|text| !text.is_empty())
                else {
                    return (
                        None,
                        Some(format!(
                            "webSearch.hostCommand[{index}] must be a non-empty string. The \
                             command is argv: one element per argument, and no element is \
                             re-split or dropped"
                        )),
                    );
                };
                argv.push(text.to_string());
            }
            if argv.is_empty() {
                return (
                    None,
                    Some(format!(
                        "webSearch says via:\"host\" for {engine} but its hostCommand is empty; \
                         there is nothing to run"
                    )),
                );
            }
            argv
        }
        Some(other) => {
            return (
                None,
                Some(format!(
                    "webSearch.hostCommand must be an array of strings (argv); got {other}. \
                     There is no shell in between: a helper this build cannot start is not \
                     offered"
                )),
            )
        }
        None => {
            return (
                None,
                Some(format!(
                    "webSearch says via:\"host\" for {engine} but names no hostCommand; there is \
                     nothing to run. Host-served search is the host's own implementation, so the \
                     declaration has to say how to start it"
                )),
            )
        }
    };
    let max_results = match object.get("maxResults") {
        None | Some(Value::Null) => 5usize,
        Some(value) => match value.as_u64() {
            Some(number) if number >= 1 && number as usize <= WEB_SEARCH_MAX_RESULTS => {
                number as usize
            }
            _ => {
                return (
                    None,
                    Some(format!(
                        "webSearch.maxResults must be 1..={WEB_SEARCH_MAX_RESULTS}; got {value}. \
                         A limit outside that range is a declaration this build cannot honour"
                    )),
                )
            }
        },
    };
    let timeout_ms = match object.get("timeoutMs") {
        None | Some(Value::Null) => HOST_SEARCH_TIMEOUT_MS,
        Some(value) => match value.as_u64() {
            // Below a second the helper cannot even start an interpreter, and the tool's own
            // deadline is 30 s: a smaller number is a declaration this build cannot honour, so it
            // is refused rather than silently raised.
            Some(number) if number >= HOST_SEARCH_TIMEOUT_MIN_MS => number,
            _ => {
                return (
                    None,
                    Some(format!(
                        "webSearch.timeoutMs must be at least {HOST_SEARCH_TIMEOUT_MIN_MS} (got \
                         {value}); the helper is a process and a deadline shorter than a process \
                         start reports a timeout for a search that was never asked"
                    )),
                )
            }
        },
    };
    let fallback = match object.get("fallback") {
        None | Some(Value::Null) => false,
        Some(Value::Bool(flag)) => *flag,
        Some(other) => {
            return (
                None,
                Some(format!(
                    "webSearch.fallback must be true or false; got {other}. Left out means the \
                     host searches the engine the user chose and nothing else"
                )),
            )
        }
    };
    (
        Some(SearchSource::Host(HostSearch {
            engine,
            command,
            max_results,
            timeout_ms,
            fallback,
        })),
        None,
    )
}

/// The optional fetch fallback: a second reader for pages this machine could not read.
///
/// Same three rules as the search declaration — silence is fine, unusable means absent, and a
/// key is *named*, never carried — plus one of its own: the backend name has to be one this
/// build can speak, because "the fetch service" is not a wire format.
fn parse_fetch_fallback(section: Option<&Value>) -> (Option<FetchFallback>, Option<String>) {
    let Some(section) = section else {
        return (None, None);
    };
    if section.is_null() {
        return (None, None);
    }
    let Some(object) = section.as_object() else {
        return (
            None,
            Some(
                "fetchFallback must be an object: {backend, endpoint, apiKeyEnv?}; nothing was \
                 declared"
                    .to_string(),
            ),
        );
    };
    let backend_name = object
        .get("backend")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if backend_name.is_empty() {
        return (
            None,
            Some("fetchFallback names no backend; there is nothing to fall back to".to_string()),
        );
    }
    if !backend_name.eq_ignore_ascii_case("deepseek") {
        return (
            None,
            Some(format!(
                "fetchFallback names the backend {backend_name:?}, which this build cannot \
                 speak: the only fallback reader it knows is `deepseek` (POST {{url}} -> \
                 {{title, content}})"
            )),
        );
    }
    let endpoint = object
        .get("endpoint")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if endpoint.is_empty() {
        return (
            None,
            Some(
                "fetchFallback names a backend but no endpoint; there is nowhere to send it to"
                    .to_string(),
            ),
        );
    }
    let parsed = match crate::web::FetchUrl::parse(&endpoint) {
        Ok(parsed) => parsed,
        Err(error) => {
            return (
                None,
                Some(format!("fetchFallback.endpoint is unusable: {error}")),
            )
        }
    };
    if parsed.scheme != "https" && !parsed.is_private_literal() {
        return (
            None,
            Some(format!(
                "fetchFallback.endpoint {endpoint} is plain http on a public host; an API key \
                 would travel in clear text"
            )),
        );
    }
    let api_key_env = object
        .get("apiKeyEnv")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|name| !name.is_empty())
        .map(str::to_string);
    let Some(name) = api_key_env.clone() else {
        return (
            None,
            Some(
                "fetchFallback names no apiKeyEnv; the service needs a key, and a fallback that \
                 fails on every call is not declared at all. The declaration names the \
                 *variable*, never the key"
                    .to_string(),
            ),
        );
    };
    match std::env::var(&name) {
        Ok(value) if !value.trim().is_empty() => {}
        Ok(_) => {
            return (
                None,
                Some(format!(
                    "fetchFallback names the key variable {name}, but it is empty in this \
                     process; the fallback would fail on every call, so it is not offered"
                )),
            )
        }
        Err(std::env::VarError::NotPresent) => {
            return (
                None,
                Some(format!(
                    "fetchFallback names the key variable {name}, but it is not set in this \
                     process; the fallback would fail on every call, so it is not offered"
                )),
            )
        }
        Err(std::env::VarError::NotUnicode(_)) => {
            return (
                None,
                Some(format!(
                    "fetchFallback names the key variable {name}, which is not valid UTF-8"
                )),
            )
        }
    }
    let timeout_ms = match object.get("timeoutMs") {
        None | Some(Value::Null) => HOST_FETCH_TIMEOUT_MS,
        Some(value) => match value.as_u64() {
            // A deadline below a second cannot cover a DNS lookup plus a slow upstream, and the
            // measured worst case here was 10.7 s. Below the floor it is a declaration this
            // build cannot honour, so it is refused rather than silently raised.
            Some(number) if number >= 1_000 => number,
            _ => {
                return (
                    None,
                    Some(format!(
                        "fetchFallback.timeoutMs must be at least 1000 (got {value}); the \
                         measured worst case on this service was a 10.7 s upstream 404"
                    )),
                )
            }
        },
    };
    (
        Some(FetchFallback {
            endpoint,
            api_key_env,
            timeout_ms,
        }),
        None,
    )
}

/// The checks that need the environment (whether the key is actually there) live here so a
/// backend that would fail on every call is never registered at all.
fn validate_backend(backend: &SearchBackend) -> Result<(), String> {
    let url = crate::web::FetchUrl::parse(&backend.endpoint)
        .map_err(|error| format!("webSearch.endpoint is unusable: {error}"))?;
    if url.scheme != "https" && !url.is_private_literal() {
        return Err(format!(
            "webSearch.endpoint {} is plain http on a public host; an API key would travel in \
             clear text",
            backend.endpoint
        ));
    }
    if let Some(name) = &backend.api_key_env {
        match std::env::var(name) {
            Ok(value) if !value.trim().is_empty() => {}
            Ok(_) => {
                return Err(format!(
                    "webSearch names the key variable {name}, but it is empty in this process; \
                     the search tool would fail on every call, so it is not offered"
                ))
            }
            Err(std::env::VarError::NotPresent) => {
                return Err(format!(
                    "webSearch names the key variable {name}, but it is not set in this process; \
                     the search tool would fail on every call, so it is not offered"
                ))
            }
            Err(std::env::VarError::NotUnicode(_)) => {
                return Err(format!(
                    "webSearch names the key variable {name}, which is not valid UTF-8"
                ))
            }
        }
    }
    Ok(())
}

/// The `mcp` section: kept raw, and its shape checked only as far as "is this the object the
/// parser expects". Everything else — each server, each transport, each limit — is
/// `pet_tools::mcp::parse_documents`'s job, because a second reader of the same fields is a
/// second spelling of them.
fn parse_mcp_section(section: Option<&Value>) -> (Option<Value>, Option<String>) {
    let Some(section) = section else {
        return (None, None);
    };
    if section.is_null() {
        return (None, None);
    }
    if !section.is_object() {
        return (
            None,
            Some(format!(
                "mcp must be an object with a `servers` array; got {section}. No server was taken"
            )),
        );
    }
    (Some(section.clone()), None)
}

fn parse_skills(
    section: Option<&Value>,
) -> (
    Vec<crate::skills::SkillRoot>,
    Vec<String>,
    Option<String>,
    Option<PathBuf>,
) {
    let Some(section) = section else {
        return (Vec::new(), Vec::new(), None, None);
    };
    if section.is_null() {
        return (Vec::new(), Vec::new(), None, None);
    };
    let Some(object) = section.as_object() else {
        return (
            Vec::new(),
            Vec::new(),
            Some("skills must be an object: {sources?, roots?, disabled?, stateFile?}".to_string()),
            None,
        );
    };
    let mut roots: Vec<crate::skills::SkillRoot> = Vec::new();
    let mut problem = None;
    // `sources` carries the provenance (`bundled` / `user` / `workspace`); `roots` is the older
    // shape and means one of the user's own directories, which is what an extra root without a
    // stated kind has always been.
    match object.get("sources") {
        None | Some(Value::Null) => {}
        Some(Value::Array(items)) => {
            for (index, item) in items.iter().enumerate() {
                let kind = item
                    .get("kind")
                    .and_then(Value::as_str)
                    .and_then(crate::skills::SkillSource::parse);
                let path = item
                    .get("path")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .unwrap_or_default();
                match (kind, path.is_empty()) {
                    (Some(kind), false) => roots.push(crate::skills::SkillRoot {
                        source: kind,
                        path: PathBuf::from(path),
                    }),
                    (None, _) => {
                        problem = Some(format!(
                            "skills.sources[{index}] names a kind this build does not know (bundled / user / workspace); the sources that could be read were kept"
                        ));
                    }
                    (_, true) => {
                        problem = Some(format!(
                            "skills.sources[{index}] has no `path`; the sources that could be read \
                             were kept"
                        ));
                    }
                }
            }
        }
        Some(other) => {
            problem = Some(format!(
                "skills.sources must be an array of {{kind, path}} objects; got {other}. No extra root was taken"
            ));
        }
    }
    match object.get("roots") {
        None | Some(Value::Null) => {}
        Some(Value::Array(items)) => {
            for (index, item) in items.iter().enumerate() {
                match item.as_str() {
                    Some(text) if !text.trim().is_empty() => roots.push(crate::skills::SkillRoot {
                        source: crate::skills::SkillSource::User,
                        path: PathBuf::from(text.trim()),
                    }),
                    _ => {
                        problem = Some(format!(
                            "skills.roots[{index}] must be a non-empty path string; the roots that could be read were kept"
                        ));
                    }
                }
            }
        }
        Some(other) => {
            problem = Some(format!(
                "skills.roots must be an array of paths; got {other}. No extra root was taken"
            ));
        }
    }
    let mut disabled = Vec::new();
    match object.get("disabled") {
        None | Some(Value::Null) => {}
        Some(Value::Array(items)) => {
            for item in items {
                if let Some(name) = item.as_str() {
                    let name = name.trim();
                    if !name.is_empty() && !disabled.contains(&name.to_string()) {
                        disabled.push(name.to_string());
                    }
                }
            }
            disabled.sort();
        }
        Some(other) => {
            problem = Some(format!(
                "skills.disabled must be an array of names; got {other}. No default was taken"
            ));
        }
    }
    // The file those switches live in. A path this build cannot use is reported like every other
    // unusable declaration: the switch state then comes from the branch log, which is the older
    // deployment, rather than from a file nobody named.
    let state_file = match object.get("stateFile") {
        None | Some(Value::Null) => None,
        Some(Value::String(path)) if !path.trim().is_empty() => Some(PathBuf::from(path.trim())),
        Some(other) => {
            problem = Some(format!(
                "skills.stateFile must be a non-empty path; got {other}. The switch state was \
                 not taken from a file"
            ));
            None
        }
    };
    (roots, disabled, problem, state_file)
}

/// What a registry is built with. One struct rather than three constructors, so a caller cannot
/// forget a piece and get a tool table that is silently smaller than the deployment.
#[derive(Default, Clone)]
pub struct HostWiring {
    pub recall: Option<Arc<dyn RecallSource>>,
    pub skill_state: Option<Arc<dyn SkillState>>,
    /// The MCP servers this deployment declared, already parsed.
    ///
    /// `None` is "this build was not told about any", which registers no `mcp:` tool at all and
    /// makes the tool table byte-for-byte what it was before this lane.
    pub mcp: Option<Arc<crate::mcp::McpServers>>,
    /// The task service this deployment runs (D6, design §16.3).
    ///
    /// `None` registers no `task.*` tool at all — that is the "subtasks off" advanced setting
    /// (`maxChildren = 0`), and byte-for-byte the tool table this build had before the lane. When
    /// it is `Some`, the four tools appear and every decision (how many children, how much budget,
    /// how deep) is the service's, not the tool's.
    pub tasks: Option<Arc<dyn crate::tasks::TaskControl>>,
    /// The background-process registry, when the caller already owns one.
    ///
    /// A rebuild of the tool table (a settings change, a new runner) must hand the same
    /// instance back: a fresh one would forget every running process, and forgetting it is not
    /// a neutral act — the entries would vanish from `exec.list` while their processes kept
    /// running.
    pub background: Option<Arc<crate::background::BackgroundProcesses>>,
    /// Unified async input source: registers the blocking `wait` entry when the host has one.
    pub async_inputs: Option<Arc<dyn pet_kernel::ports::AsyncInputSource>>,
    pub tools: HostTools,
    pub test_tools: bool,
}

impl HostWiring {
    /// The declaration alone, with no ports (what a test of the declaration needs).
    pub fn declared(tools: &HostTools) -> HostWiring {
        HostWiring {
            tools: tools.clone(),
            ..HostWiring::default()
        }
    }

    /// The skills config for one workspace: the workspace default plus the declared roots.
    pub fn skills_config(&self, workspace: &std::path::Path) -> SkillsConfig {
        let mut config = SkillsConfig::for_workspace(workspace);
        for root in &self.tools.skills_roots {
            config = config.with_source_root(root.source, root.path.clone());
        }
        config
    }
}
