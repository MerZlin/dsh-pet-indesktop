//! Controlled tools: the only code in the harness that touches the world.
//!
//! Each tool reports what it observed about its target *before* authorization
//! (`prepare`), can re-establish that identity at the exec point (`recheck`), and
//! reports outcomes honestly — including `outcome_unknown` when a killed child
//! could not be confirmed gone.

use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::canonical::{is_digest, payload_digest, sha256_digest};
use pet_kernel::event::{EffectClass, ErrorClass, Outcome, RiskLevel, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, ExecShape, MismatchClass, PreparedCall, RecheckOutcome,
    TargetObservation, Tool, ToolContext, ToolDescriptor, ToolError, ToolExecution, ToolMediaFact,
    ToolRegistry, TOOL_MEDIA_KEY, VISION_BASIS_NATIVE, VISION_BASIS_NONE,
};
use pet_kernel::token_estimate::{
    billed_bytes, billed_bytes_of, tokens_from_billed, BYTES_PER_TOKEN,
};
use pet_kernel::CancelToken;
use pet_kernel::ToolTarget;

mod ask;
pub mod background;
mod child_wire;
mod doc;
mod edit;
mod exec_scope;
mod findstr;
pub mod goal;
pub mod goal_criteria;
mod heavy_search;
mod memory;
mod memory_read;
pub mod output_blob;
mod path_identity;
mod plan;
pub mod process_limits;
mod process_tree;
mod read_ledger;
mod recall;
mod recall_index;
mod repeat_read;
pub mod rewind;
mod scratch;
mod search;
#[cfg(test)]
mod test_support;
mod walk;
mod workspace_changes;
pub use workspace_changes::{path_is_covered_by_scan, path_is_covered_by_scan_display};
pub mod workspace_identity;

pub mod doc_worker;
pub mod host;
pub mod host_search;
pub mod mcp;
mod pdf_text;
pub mod schedule;
pub mod skills;
pub mod task_merge;
pub mod tasks;
pub mod verify_on_write;
pub mod wait;
pub mod web;

pub use ask::{Ask, ASK_ANSWER_BYTES, ASK_VERSION};
pub use doc::{
    docx_body_text, docx_images, read_document, DocRead, DocReplace, DocumentText, DocxImages,
};
pub use edit::FsEdit;
pub use host::{HostSearch, HostTools, HostWiring, SearchSource, HOST_TOOLS_ENV};
pub use memory::{
    explicit_remember_request, user_asked_to_remember, MemoryProposal, MemoryProposalOutcome,
    MemoryPropose, MemoryRemember, MEMORY_KINDS, MEMORY_REMEMBER_TOOL, MEMORY_REMEMBER_VERSION,
    MEMORY_SCOPES, MEMORY_TEXT_MAX_CHARS,
};
pub use memory_read::{
    render_line, MemoryEntryView, MemoryQueryAnswer, MemoryQueryRequest, MemoryQueryTool,
    MemoryReadFault, MemoryReadScope, MemoryReadSource, MemoryReadTool, MEMORY_QUERY_ANSWER_BYTES,
    MEMORY_QUERY_DEFAULT_LIMIT, MEMORY_QUERY_MAX_LIMIT, MEMORY_QUERY_TEXT_MAX_CHARS,
    MEMORY_QUERY_TOOL, MEMORY_READ_ANSWER_BYTES, MEMORY_READ_TOOL, MEMORY_READ_VERSION,
};
pub use plan::{
    apply_plan_update, plan_from_arguments, DeliveryCheck, DeliveryCheckStatus, Plan,
    PlanCompletion, PlanCounts, PlanError, PlanItem, PlanLimits, PlanRevision, PlanStatus,
    PlanUpdate, PLAN_COMPLETION_BASIS, PLAN_ID_MAX_CHARS, PLAN_ITEM_MAX_CHARS, PLAN_MAX_ITEMS,
    PLAN_TOOL,
};
pub use read_ledger::{
    forget_session_for_tests, invalidate_read_exposure, invalidate_read_exposure_at,
    restore_file_observations, RecoveredFileObservation,
};
pub use recall::{
    recall_call, recall_query, Recall, RecallAnswer, RecallCall, RecallFault, RecallQuery,
    RecallRecord, RecallScope, RecallSearch, RecallSource, RECALL_MAX_RECORDS,
    RECALL_OUTPUT_MAX_BYTES, RECALL_TOOL,
};
pub use recall_index::{
    IndexEntry, OutputMatch, SearchCursor, SearchHit, SearchRequest, SearchTerm, TurnIndex,
    TurnSpan, RECALL_SEARCH_OUTPUT_SCAN_MAX_BYTES, RECALL_SEARCH_QUERY_MAX_CHARS,
    RECALL_SEARCH_SCAN_MAX_RECORDS, SEARCH_CURSOR_PREFIX,
};
pub use search::{FsGlob, FsSearch};
pub use skills::{
    SkillList, SkillRead, SkillScope, SkillState, SkillUpdate, SkillsConfig, SkillsState,
    SKILL_LIST_TOOL, SKILL_READ_TOOL, SKILL_UPDATE_TOOL,
};
pub use web::{
    FetchFallback, SearchBackend, SearchBackendKind, WebFetch, WebSearch, WEB_FETCH_TOOL,
    WEB_SEARCH_TOOL,
};

/// Version 4 is the two ceilings and the statement of which one arrives first: one answer is
/// bounded by a **character** and an **estimated token** ceiling, and the truncation names the
/// one that ended it. Version 3 bounded the answer in bytes — the same unit the refused
/// `offset`/`limit` arguments spoke, which a model cannot see: 65 536 bytes is a page of English
/// and a third of a page of Chinese, so the same call read different amounts of text depending on
/// the script and the answer never said why.
///
/// Version 3 is the line-addressed window: `startLine` and `lineCount` name which lines the
/// answer carries, every line it carries is prefixed with its own number, and the continuation
/// names the line to start at next.
///
/// Version 2 addressed the same window in **bytes** (`offset`/`limit`) — a unit the model
/// cannot see: 4 096 bytes is sixty lines of prose or one minified line, and the answer carried
/// bare bytes with no line numbers at all, so quoting a line meant counting them by hand. Both
/// halves of that are gone: the window is lines and so is the answer.
///
/// Version 1 answered with a prefix and stopped, so a file longer than the budget had no second
/// half a model could ask for (B06).
pub const FS_READ_VERSION: &str = "4";
pub const FS_LIST_VERSION: &str = "1";
pub const FS_WRITE_VERSION: &str = "1";
/// Version 2 records the whole output and answers with a bounded preview of it;
/// version 1 concatenated stdout and stderr and cut the result at the inline budget,
/// which lost stderr first and left no copy of the rest anywhere.
///
/// Version 3 is the argument contract: `args` and `timeoutMs` are validated (an element
/// that is not a string, and a deadline outside its declared range, are refusals instead
/// of silent repairs) and the answer carries the process-tree facts — whether the child
/// was inside a job object, how many processes it left behind, and whether the tree was
/// confirmed empty before quiescence was claimed.
pub const EXEC_RUN_VERSION: &str = "3";

/// The most *bytes* one `fs.read` answer may weigh: a backstop, not a ceiling.
///
/// Two ceilings bound a read ([`DEFAULT_READ_MAX_CHARS`], [`DEFAULT_READ_MAX_TOKENS`]), and both
/// are stated in units a reader can check against the answer itself. This number exists for the
/// case neither of them reaches: a line reaches the token ceiling at
/// `DEFAULT_READ_MAX_TOKENS × BYTES_PER_TOKEN` = 48 000 billed bytes, and a character is never
/// billed fewer bytes than its UTF-8 length, so a normal answer never comes near 65 536 — but a
/// bug in the accounting would, and a file is not allowed to turn into a memory claim. It is
/// also the `max_output_bytes` the descriptor declares, so the backstop the model is told about
/// is the one the collector enforces.
const DEFAULT_READ_LIMIT: u64 = 64 * 1024;
const DEFAULT_OUTPUT_LIMIT: u64 =
    pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64;

/// The characters one `fs.read` answer may carry, unless the host declares otherwise.
///
/// It is [`DELIVERED_TOOL_TEXT_CHARS`], the page the context layer hands onward, and that is the
/// reason it is not larger: an answer longer than that page is cut *above* this tool, and a cut
/// up there has no `startLine` to continue from — the answer would name lines the model never
/// received. `doc.read` bounds its pages by the same number for the same reason.
const DEFAULT_READ_MAX_CHARS: u64 = DELIVERED_TOOL_TEXT_CHARS as u64;

/// The estimate of tokens one `fs.read` answer may carry, unless the host declares otherwise.
///
/// **An estimate, never a measurement**: the real tokenizer belongs to the endpoint and this
/// build has never had one, so the number comes from the shared
/// [`pet_kernel::token_estimate::estimate_tokens`] arithmetic the context layer charges the
/// window with: each ASCII character bills one byte, every other character bills
/// [`pet_kernel::token_estimate::WIDE_CHAR_BYTES`] (five) bytes, and the sum is divided by
/// [`BYTES_PER_TOKEN`] once. The declared ceiling and the window spend are therefore the same
/// unit — an ASCII page hits the 24 000-character ceiling first (about 6 000 estimated tokens),
/// while a Chinese page reaches 12 000 estimated tokens at about 9 600 characters (48 000 billed
/// bytes). Both ceilings are reachable, which a pair whose character ceiling is four times its
/// token ceiling would not be.
const DEFAULT_READ_MAX_TOKENS: u64 = 12_000;

/// The narrowest ceilings a host may declare for `fs.read`.
///
/// A ceiling that cannot hold one numbered line is not a ceiling — it is a read that answers with
/// nothing and cannot be continued from, which is the failure this tool exists to end. These
/// floors are stated rather than inferred from the defaults so a declaration below them is
/// refused with a reason instead of quietly answering an empty page.
const MIN_READ_MAX_CHARS: u64 = 1_024;
const MIN_READ_MAX_TOKENS: u64 = 256;

/// The longest byte sequence one UTF-8 character occupies.
const UTF8_MAX_BYTES: usize = 4;

/// The two ceilings one `fs.read` answer is cut by, whichever arrives first.
///
/// Characters and estimated tokens are the units a model can observe and reason about: a
/// character is what the answer visibly holds, and a token is what the window is spent in.
/// Bytes are neither — a byte count is a third of the characters in Chinese and one per
/// character in English, which is why the byte window `offset`/`limit` used to speak is refused
/// as an argument (`fs_read_refuses_a_window_it_cannot_honour`) and why bytes survive only as the
/// backstop `DEFAULT_READ_LIMIT` describes.
///
/// The host may declare its own pair through the launch declaration
/// ([`HostTools::parse`]'s `readLimits`), which is the same channel every other capability
/// switch arrives on, so the numbers a deployment runs with are the numbers it wrote down.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ReadLimits {
    /// The most characters one answer may carry.
    pub max_chars: u64,
    /// The most *estimated* tokens one answer may carry.
    pub max_tokens: u64,
}

impl Default for ReadLimits {
    fn default() -> ReadLimits {
        ReadLimits {
            max_chars: DEFAULT_READ_MAX_CHARS,
            max_tokens: DEFAULT_READ_MAX_TOKENS,
        }
    }
}

impl ReadLimits {
    /// The widest pair a declaration may name: past either of these, a ceiling could not be the
    /// one that arrived first, and a limit that cannot arrive is a lie in the declaration.
    ///
    /// `max_chars` stops at the delivery page (a longer answer is cut above this tool, with no
    /// line cursor), and `max_tokens` stops where the byte backstop would take over
    /// (`DEFAULT_READ_LIMIT` bytes is that many billed bytes at four per token, and rendered
    /// bytes never exceed billed bytes).
    pub const WIDEST: ReadLimits = ReadLimits {
        max_chars: DEFAULT_READ_MAX_CHARS,
        max_tokens: DEFAULT_READ_LIMIT / BYTES_PER_TOKEN,
    };
}

/// Registers the production tool set against one workspace root.
///
/// This is the surface a model may name in a real turn, so it holds only tools that do
/// work a user asked for. The test probes — `test.sleep`, which holds a turn open for a
/// named duration, and `test.gate`, which holds it until a test endpoint says go — are not
/// among them; they live behind [`test_registry`].
///
/// The three capabilities that need something only the host has are absent here by
/// construction: `recall` needs a log, `web.search` needs a backend, and `skill.update` needs
/// somewhere to persist a decision. [`registry_with_host`] is the constructor that takes them;
/// a capability with nothing behind it is not registered at all rather than being offered as a
/// switch that always refuses (B10/B11).
pub fn registry(workspace_root: &Path) -> ToolRegistry {
    registry_with_host(workspace_root, HostWiring::default())
}

/// The production set plus the probes the harness tests need, registered explicitly.
///
/// A test that wants `test.sleep` or `test.gate` says so by calling this instead of
/// `registry()`; nothing in production can reach the probes by accident, and no environment
/// variable switches a capability on behind the caller's back (B14/F15).
pub fn test_registry(workspace_root: &Path) -> ToolRegistry {
    registry_with_host(
        workspace_root,
        HostWiring {
            test_tools: true,
            ..HostWiring::default()
        },
    )
}

/// The tool table one deployment really offers.
///
/// Every optional capability is here once, and only when it has what it needs:
///
/// * `recall` — with a [`RecallSource`] (the host owns the store);
/// * `web.search` — with a [`SearchBackend`] the host declared and this build can speak;
/// * `skill.update` — with a [`SkillState`] to read the recorded decision from.
///
/// `web.fetch`, `skill.list` and `skill.read` need no host wiring: reading a public page and
/// reading a local document are the tool's own business.
pub fn registry_with_host(workspace_root: &Path, wiring: HostWiring) -> ToolRegistry {
    let mut registry = ToolRegistry::new();
    // The page reader is always registered; the optional second reader is attached only when
    // the host declared one, so the default deployment keeps the plain local reader.
    let fetch = match wiring.tools.fetch_fallback.clone() {
        Some(fallback) => WebFetch::with_fallback(
            std::time::Duration::from_millis(crate::web::WEB_FETCH_TIMEOUT_MS),
            fallback,
        ),
        None => WebFetch::default(),
    };
    registry
        // `fs.read` is the one tool whose ceilings the host may move: the pair it declared
        // (`readLimits`) is what this instance cuts at, and its absence is the default pair.
        .register(Arc::new(FsRead::with_limits(
            wiring.tools.read_limits.unwrap_or_default(),
        )))
        .register(Arc::new(FsList))
        .register(Arc::new(FsWrite))
        .register(Arc::new(FsSearch))
        .register(Arc::new(FsGlob))
        .register(Arc::new(FsEdit))
        .register(Arc::new(DocRead::with_workers(
            wiring.tools.document_workers.clone(),
            wiring.tools.document_worker_problem.clone(),
        )))
        .register(Arc::new(DocReplace))
        .register(Arc::new(ExecRun))
        .register(Arc::new(PlanUpdate));
    // A process that outlives the call needs an owner, so the three tools share one registry
    // of them. The harness hands the same instance back on a rebuild (`wiring.background`), so
    // changing a setting does not abandon — and thereby kill — what is already running.
    let background = wiring
        .background
        .clone()
        .unwrap_or_else(|| Arc::new(background::BackgroundProcesses::new()));
    registry
        .register(Arc::new(background::ExecStart::new(Arc::clone(
            &background,
        ))))
        .register(Arc::new(background::ExecList::new(Arc::clone(&background))))
        .register(Arc::new(background::ExecStop::new(background)))
        // Asking the person is not an optional capability: it is how a turn that needs one
        // fact from its user keeps going instead of guessing. The interaction itself is the
        // loop's (it writes the two durable facts and waits); the tool only declares it.
        .register(Arc::new(Ask::new()))
        .register(Arc::new(fetch));
    if let Some(source) = wiring.recall.clone() {
        registry.register(Arc::new(Recall::new(source)));
    }
    if let Some(source) = wiring.tools.web_search.clone() {
        // Two wires, one tool: a JSON backend this build speaks, or the host's own
        // implementation of an engine this build cannot (W11-WEBBRIDGE). The tool's name is the
        // same either way — the user turned on "search", not "search via a particular product".
        registry.register(Arc::new(WebSearch::from_source(source)));
    }
    if let Some(servers) = wiring.mcp.clone() {
        // One `mcp:<serverId>:<tool>` per tool the servers declare, plus the capability-group
        // tools of the groups a server actually declared. A server that fails contributes
        // nothing here and leaves every other entry untouched: its failure is one state row.
        for tool in servers.discover_tools(&CancelToken::new()) {
            registry.register(tool);
        }
    }
    if let Some(control) = wiring.tasks.clone() {
        // Subtasks are on: four tools, and the service behind them owns every limit. Absent means
        // the advanced setting says 0, and then there is no tool to talk to.
        crate::tasks::register_tools(&mut registry, control);
    }
    if let Some(source) = wiring.async_inputs.clone() {
        registry.register(Arc::new(wait::WaitTool::new(source)));
    }
    if wiring.test_tools {
        registry.register(Arc::new(SlowProbe::new()));
        // Two probes, two shapes of "hold the turn open": a duration the script names, and a
        // handoff the test decides. A test with work to do mid-turn cannot name the duration.
        registry.register(Arc::new(GateProbe::new()));
    }
    // The three skill tools are registered **last**, and that order is load-bearing: `skill.list`
    // and `skill.read` answer a skill's `requires-tools` declaration from the table they were
    // constructed with, so a table read before the last tool lands would accuse a tool that is
    // right here of being absent. Reading `registry.names()` after every other registration is
    // the only way to hand over the table this build offers — and the three skill tools are added
    // by name because they are this very registration, so they cannot be in `names()` yet.
    let mut tool_names = registry.names();
    tool_names.push(crate::skills::SKILL_LIST_TOOL.to_string());
    tool_names.push(crate::skills::SKILL_READ_TOOL.to_string());
    if wiring.skill_state.is_some() {
        tool_names.push(crate::skills::SKILL_UPDATE_TOOL.to_string());
    }
    let skills = wiring
        .skills_config(workspace_root)
        .with_tool_names(tool_names);
    // One home for a skill's switch when the host declared the file it keeps them in: the state
    // the tools read and the state they write are that file, and the host's settings page writes
    // the same one — so "the page says off" and "the model can use it" cannot both be true. With
    // no file declared the older home stands: the branch log's last `skill.update` answer.
    let state_file = wiring
        .tools
        .skills_state_file
        .clone()
        .map(crate::skills::SkillStateFile::new);
    let skill_state = match &state_file {
        Some(file) => Some(Arc::new(crate::skills::FileSkillState::new(file.clone()))
            as Arc<dyn crate::skills::SkillState>),
        None => wiring.skill_state.clone(),
    };
    registry
        .register(Arc::new(SkillList::new(
            skills.clone(),
            skill_state.clone(),
        )))
        .register(Arc::new(SkillRead::new(
            skills.clone(),
            skill_state.clone(),
        )));
    if let Some(state) = skill_state {
        // A switch with nowhere to persist the decision is not offered: the model must not be
        // able to "switch off" a skill and have it come back on the next turn.
        let update = SkillUpdate::new(skills, state);
        let update = match &state_file {
            Some(file) => update.with_state_file(file.clone()),
            None => update,
        };
        registry.register(Arc::new(update));
    }
    workspace_root_guard(&registry, workspace_root);
    registry
}

/// The production set plus `recall`, reading the log a host wires in.
///
/// `recall` is not in [`registry`] because it has nothing to read without a source: a tool
/// that always refused would be a switch that lies, and a tool that guessed would be worse.
/// The host owns the store, so it owns the [`RecallSource`] — `pet-tools` holds no store
/// handle and `pet-tools -> pet-store` is not an edge this architecture allows.
pub fn registry_with_recall(workspace_root: &Path, source: Arc<dyn RecallSource>) -> ToolRegistry {
    registry_with_host(
        workspace_root,
        HostWiring {
            recall: Some(source),
            ..HostWiring::default()
        },
    )
}

/// The explicit test surface with `recall` wired to a test source.
pub fn test_registry_with_recall(
    workspace_root: &Path,
    source: Arc<dyn RecallSource>,
) -> ToolRegistry {
    registry_with_host(
        workspace_root,
        HostWiring {
            recall: Some(source),
            test_tools: true,
            ..HostWiring::default()
        },
    )
}

/// The production registry does not need the workspace bound into the tool: the
/// permission layer owns scope, and the tool only records what it saw. The
/// function exists so callers cannot forget which root a registry was built for.
fn workspace_root_guard(_registry: &ToolRegistry, _root: &Path) {}

/// The wording every tool's `path` parameter carries in its schema.
///
/// The contract used to be learnable only from a refusal, one wasted round trip per
/// call, and a real model spent 14 calls on it before the turn died
/// (`evidence/45/d1-coding/FINDING-relative-paths.md`). The schema now states the rule
/// up front in the same words the resolver uses, so one wording serves every tool.
pub(crate) const PATH_PARAM_DESCRIPTION: &str =
    "Path: absolute (D:/work/file.txt) or workspace-relative; `..` escape refused.";

fn absolute_argument(
    arguments: &Value,
    name: &str,
    ctx: &ToolContext,
) -> Result<String, ToolError> {
    let value = arguments
        .get(name)
        .and_then(|value| value.as_str())
        .ok_or_else(|| ToolError::invalid_input(format!("{name} must be a string")))?;
    // Absolute paths are taken as given; a relative one is resolved against the turn's
    // workspace, which is where a model's "current directory" is. The resolver refuses a
    // `..` climb, so an out-of-scope relative path never reaches the permission layer.
    let root = pet_kernel::paths::display_path(&ctx.workspace_root);
    let resolved = pet_kernel::paths::resolve_against_workspace(&root, value).map_err(|reason| {
        ToolError::invalid_input(format!(
            "{name} is not usable as a target: {reason} (got {value:?}); the workspace root is {root}"
        ))
    })?;
    normalize_tool_path(&resolved).map_err(|reason| {
        // The model reads this message and gets one more chance; a bare "invalid
        // path" taught it nothing (a real model kept sending backslashes).
        ToolError::invalid_input(format!(
            "{name} is not usable as a target: {reason}. Write the path with forward \
             slashes, for example D:/work/file.txt or a path relative to the workspace \
             root (got {value:?})"
        ))
    })
}

/// Tool-side path normalization.
///
/// The contract's normalized form uses `/`. On Windows a backslash is the same
/// separator, so the platform's own spelling is accepted and folded before the
/// contract's rule is applied; on other platforms a backslash is a legal
/// character in a file name and rewriting it would silently address another
/// file, so it stays an error.
fn normalize_tool_path(raw: &str) -> Result<String, &'static str> {
    let candidate: std::borrow::Cow<'_, str> = if cfg!(windows) && raw.contains('\\') {
        std::borrow::Cow::Owned(raw.replace('\\', "/"))
    } else {
        std::borrow::Cow::Borrowed(raw)
    };
    if candidate.trim().is_empty() {
        return Err("the path is empty");
    }
    if candidate.contains('\\') {
        return Err("the path contains a backslash; a normalized path uses '/'");
    }
    if !(candidate.starts_with('/')
        || candidate.starts_with("//")
        || (candidate.len() >= 3
            && candidate.as_bytes()[1] == b':'
            && candidate.as_bytes()[2] == b'/'))
    {
        return Err("the path is not absolute");
    }
    pet_permission_lite_normalize(&candidate).ok_or("the path is not a normalized absolute path")
}

/// Minimal in-crate copy of the contract's normalization, kept here so a tool
/// cannot invent a target string the permission layer would normalize differently.
fn pet_permission_lite_normalize(raw: &str) -> Option<String> {
    if raw.trim().is_empty() || raw.contains('\\') {
        return None;
    }
    let replaced = raw;
    if replaced.contains("/../") || replaced.ends_with("/..") || replaced.contains("/./") {
        return None;
    }
    let (anchor, rest) = if replaced.len() >= 3
        && replaced.as_bytes()[1] == b':'
        && replaced.as_bytes()[2] == b'/'
    {
        (&replaced[..3], &replaced[3..])
    } else if let Some(rest) = replaced.strip_prefix("//") {
        let (server, tail) = rest.split_once('/')?;
        if server.is_empty() || tail.is_empty() {
            return None;
        }
        let anchor_len = 2 + server.len() + 1;
        (&replaced[..anchor_len], tail)
    } else if let Some(rest) = replaced.strip_prefix('/') {
        ("/", rest)
    } else {
        return None;
    };
    let trimmed: Vec<String> = rest
        .split('/')
        .map(|segment| segment.trim_end_matches(['.', ' ']).to_string())
        .filter(|segment| !segment.is_empty())
        .collect();
    let mut out = anchor.to_string();
    out.push_str(&trimmed.join("/"));
    Some(out)
}

/// The path the operating system will actually touch.
///
/// A normalized string is a *lexical* claim. A junction or symlink that lives
/// inside the workspace can make a lexically-inside path land somewhere else
/// entirely, so scope cannot be decided on the string: the deepest existing
/// ancestor is canonicalized (which resolves junctions, symlinks and 8.3 short
/// names) and the remaining segments are appended.
///
/// Nothing here decides policy — it only makes sure the permission layer is asked
/// about the object that will be written, not about the spelling that was typed.
fn resolve_physical(normalized: &str) -> String {
    let mut tail: Vec<String> = Vec::new();
    let mut cursor = std::path::PathBuf::from(normalized);
    loop {
        if let Ok(canonical) = cursor.canonicalize() {
            let mut resolved = pet_kernel::paths::strip_verbatim(&canonical.display().to_string());
            for segment in tail.iter().rev() {
                if !resolved.ends_with('/') {
                    resolved.push('/');
                }
                resolved.push_str(segment);
            }
            return resolved;
        }
        let Some(name) = cursor
            .file_name()
            .map(|name| name.to_string_lossy().to_string())
        else {
            break;
        };
        tail.push(name);
        match cursor.parent() {
            Some(parent) if parent != cursor => cursor = parent.to_path_buf(),
            _ => break,
        }
    }
    // Nothing on the path exists (a network share, a missing drive): keep the
    // normalized string rather than inventing a location.
    normalized.to_string()
}

/// Refuses a target that lands outside the turn's workspace.
///
/// Scope is the permission layer's decision, but a tool that *walks* a tree has
/// to make the same check itself: `fs.search` and `fs.glob` read files one by
/// one, and a junction inside the workspace resolves somewhere else entirely.
/// The comparison is made on the physical path for exactly that reason.
///
/// **The fence is conditional, and `ctx.outside_workspace` is the condition.** One tier —
/// the one whose name says 「本机自动执行」 — tells the harness that the task involves this
/// machine, not this one directory, and the layer that says so is the same boolean the
/// permission layer's `HG-CROSS-SCOPE` / `HG-READ-SCOPE` read (`ExecTier::answers_scope`).
/// Leaving this function fenced would produce exactly the half-opened state the plan warns
/// about: a turn that may write a file the harness then refuses to read back.
///
/// What does **not** follow the tier is anything about *what* a location is: a credential
/// root, a trust root and a journal root stay layer-A denies no matter how far the reach
/// goes, and that decision is not made here.
pub(crate) fn ensure_inside_workspace(
    normalized: &str,
    ctx: &ToolContext,
) -> Result<(), ToolError> {
    if ctx.outside_workspace {
        return Ok(());
    }
    let physical = resolve_physical(normalized);
    let root = resolve_physical(&pet_kernel::paths::display_path(&ctx.workspace_root));
    if within_root(&physical, &root) {
        Ok(())
    } else {
        Err(ToolError::invalid_input(format!(
            "{physical} is outside the workspace {root}; a tool may only touch paths inside the fence"
        )))
    }
}

/// Whether `candidate` is `root` or below it, compared on already-physical text.
///
/// Split out of [`ensure_inside_workspace`] because `exec.run` asks the same question about
/// the locations its *arguments* name (`exec_scope`): one comparison, so a path can never be
/// inside the fence for one tool and outside it for another.
pub(crate) fn within_root(candidate: &str, root: &str) -> bool {
    let case_insensitive = cfg!(windows);
    let (candidate_key, root_key) = if case_insensitive {
        (candidate.to_lowercase(), root.to_lowercase())
    } else {
        (candidate.to_string(), root.to_string())
    };
    candidate_key == root_key
        || candidate_key
            .strip_prefix(root_key.trim_end_matches('/'))
            .map(|rest| rest.starts_with('/'))
            .unwrap_or(false)
}

fn observe_file(normalized: &str) -> TargetObservation {
    let physical = resolve_physical(normalized);
    let normalized = physical.as_str();
    let path = Path::new(normalized);
    match read_bounded(path) {
        Ok(read) => TargetObservation {
            normalized: normalized.to_string(),
            target_kind: TargetKind::File,
            version_state: VersionState::Present,
            object_identity: Some(format!("file:{}:{}", read.size, read.digest)),
            version: Some(read.digest),
        },
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => TargetObservation {
            normalized: normalized.to_string(),
            target_kind: TargetKind::File,
            version_state: VersionState::Absent,
            version: None,
            object_identity: None,
        },
        Err(error) => TargetObservation {
            normalized: normalized.to_string(),
            target_kind: TargetKind::File,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(format!("unreadable:{error}")),
        },
    }
}

/// What one bounded pass over a file established.
struct FileFacts {
    /// The digest of the *whole* file, which is what a version claim needs.
    digest: String,
    /// How many bytes the file is.
    size: u64,
}

/// Describes a file with one streaming pass: its whole-file digest and its size.
///
/// `std::fs::read` made the memory a tool needed to describe a file proportional to the
/// file — observing a 2 GB log cost 2 GB. Neither number the tool needs is the file's
/// content, so both come out of a pass over a fixed buffer. What an answer may *carry* is a
/// window, and `read_window` addresses that separately (B06).
fn read_bounded(path: &Path) -> std::io::Result<FileFacts> {
    use sha2::{Digest, Sha256};
    let mut file = std::fs::File::open(path)?;
    let mut hasher = Sha256::new();
    let mut buffer = vec![0u8; READ_BUFFER_BYTES];
    let mut size = 0u64;
    loop {
        let read = match file.read(&mut buffer) {
            Ok(0) => break,
            Ok(read) => read,
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error),
        };
        hasher.update(&buffer[..read]);
        size += read as u64;
    }
    Ok(FileFacts {
        digest: format!(
            "{}{}",
            pet_kernel::canonical::DIGEST_PREFIX,
            hex_of(&hasher.finalize())
        ),
        size,
    })
}

/// Lowercase hex of raw bytes — the digest, not a digest *of* the digest.
///
/// `canonical::sha256_hex` hashes what it is given, so calling it on a finished digest
/// would describe the digest instead of the file.
fn hex_of(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push(DIGITS[(byte >> 4) as usize] as char);
        out.push(DIGITS[(byte & 0x0f) as usize] as char);
    }
    out
}

/// The chunk a bounded read works in: small enough that a file's size is not a memory
/// claim, large enough that the syscall count stays sane.
const READ_BUFFER_BYTES: usize = 64 * 1024;

/// The line window one `fs.read` call asked for.
///
/// The unit is the **line**, because that is the unit a reader of the answer sees. A byte
/// window made the caller do arithmetic in a unit it cannot observe: the same call read eighty
/// lines of prose or one minified line, and a line quoted from the answer had no number.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct LineWindow {
    /// The 1-based line the answer starts at.
    start: u64,
    /// How many lines the answer may carry; `None` reads to the end of the file inside the
    /// answer's ceilings.
    count: Option<u64>,
}

impl LineWindow {
    /// Whether the caller narrowed the read at all. A picture read states the window it did not
    /// apply, and a window nobody named is not worth a sentence.
    fn narrows_the_whole_file(&self) -> bool {
        self.start != 1 || self.count.is_some()
    }
}

/// What one line-addressed window established.
struct LineRead {
    /// The lines the answer carries, each prefixed with its own number.
    text: String,
    /// The line the answer starts at (1-based).
    start: u64,
    /// The last line the answer carries; `None` when it carries no line at all.
    end: Option<u64>,
    /// How many lines the answer carries.
    lines: u64,
    /// How many lines the file has.
    total: u64,
    /// Whether a line after this answer remains to be read — a statement about the file's lines,
    /// not about the answer's completeness. A last line cut inside itself is `eof` (there is no
    /// further line to ask for) and still not the whole file, which is why `cut_line` is its own
    /// fact: the two answer different questions and collapsing them would make `nextStartLine`
    /// name a line that does not exist.
    eof: bool,
    /// Whether the last line carried was cut inside itself — one line longer than every ceiling
    /// the answer has. Its remainder has no line address, so the answer says so instead of
    /// pretending `nextStartLine` continues it. What was carried is `usage`, which counts it in
    /// the units the ceilings are stated in.
    cut_line: bool,
    /// The file's size in bytes — a fact about the file, not about the window.
    size: u64,
    /// What the answer spent, in the units its ceilings are stated in.
    usage: AnswerUsage,
    /// The ceiling that ended the answer before the file did; `None` when the window stopped on a
    /// line boundary the caller asked for (`lineCount`) or the file ended.
    ceiling: Option<ReadCeiling>,
}

impl LineRead {
    /// The line a continuation would start at, which exists only when a line is left.
    fn next_start(&self) -> Option<u64> {
        if self.eof {
            return None;
        }
        Some(self.end.map(|end| end + 1).unwrap_or(self.start))
    }
}

/// What one answer has spent so far, in the units its ceilings are stated in.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct AnswerUsage {
    /// Characters of rendered answer, counted as characters and not bytes: a Chinese page of
    /// 9 600 characters is 28 800 bytes, and a byte count would call it three times the page.
    chars: u64,
    /// The rendered answer's bytes, which is what the byte backstop measures.
    bytes: u64,
    /// Billed bytes under the shared token estimate: one per ASCII character,
    /// [`pet_kernel::token_estimate::WIDE_CHAR_BYTES`] per non-ASCII character. Tracked as the
    /// answer grows so the token ceiling can be checked without re-scanning the rendered text.
    billed: u64,
}

impl AnswerUsage {
    /// Estimated tokens of the answer, in the context window's unit.
    ///
    /// The same arithmetic [`pet_kernel::token_estimate::estimate_tokens`] applies to a
    /// prompt, so an English answer and a Chinese answer are both charged what the window
    /// spends. It is not a tokenization: no tokenizer for any endpoint lives in this build.
    fn tokens(self) -> u64 {
        tokens_from_billed(self.billed)
    }
}

/// The ceiling that ended an answer.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ReadCeiling {
    Chars,
    Tokens,
    /// The descriptor's `max_output_bytes`, which is the backstop and not a ceiling a normal
    /// answer reaches — see [`DEFAULT_READ_LIMIT`].
    Bytes,
}

impl ReadCeiling {
    /// The name this ceiling is called by in the answer and in its `details` — the same spelling
    /// the declaration and the descriptor use, so a caller can match on it instead of parsing a
    /// sentence.
    fn key(self) -> &'static str {
        match self {
            ReadCeiling::Chars => "max_chars",
            ReadCeiling::Tokens => "max_tokens",
            ReadCeiling::Bytes => "max_output_bytes",
        }
    }

    /// What this ceiling allows, for a sentence that has to name the number it hit.
    fn allowance(self, limits: ReadLimits) -> u64 {
        match self {
            ReadCeiling::Chars => limits.max_chars,
            ReadCeiling::Tokens => limits.max_tokens,
            ReadCeiling::Bytes => DEFAULT_READ_LIMIT,
        }
    }

    /// What the answer spent, said in the unit this ceiling is stated in.
    fn spent(self, usage: AnswerUsage) -> String {
        match self {
            ReadCeiling::Chars => format!("{} character(s)", usage.chars),
            // The `~` is the whole point: this count is an estimate over bytes, not a
            // tokenizer's output, and an answer that printed it as exact would be lying about
            // what it knows.
            ReadCeiling::Tokens => format!("~{} estimated token(s)", usage.tokens()),
            ReadCeiling::Bytes => format!("{} byte(s)", usage.bytes),
        }
    }

    /// Names the first bound exceeded by this numbered output. Simultaneous crossings
    /// prefer characters, then tokens, then the byte backstop.
    fn exceeded(usage: AnswerUsage, limits: ReadLimits) -> Option<Self> {
        if usage.chars > limits.max_chars {
            Some(Self::Chars)
        } else if usage.tokens() > limits.max_tokens {
            Some(Self::Tokens)
        } else if usage.bytes > DEFAULT_READ_LIMIT {
            Some(Self::Bytes)
        } else {
            None
        }
    }
}

/// Collects numbered lines from a file in **one** streaming pass.
///
/// One pass, not two: the bytes that render the window are the bytes count the file's lines, so
/// `totalLines` — which the answer states — costs no second read. Memory stays bounded by the
/// answer's ceilings plus one chunk: a 32 MiB file with no newline in it is a single line, and
/// holding that line to measure it would be holding the whole file.
struct LineCollector {
    window: LineWindow,
    /// The two ceilings the answer is cut by, first-come-first-cut.
    limits: ReadLimits,
    rendered: String,
    /// Characters of `rendered`, tracked as lines are carried: the ceiling is stated in
    /// characters, and recounting the whole answer per line would make a long page quadratic.
    rendered_chars: u64,
    /// Billed bytes of `rendered`, tracked beside `rendered_chars` for the same reason.
    rendered_billed: u64,
    carried: u64,
    end: Option<u64>,
    cut_line: bool,
    /// The 1-based number of the line the cursor is on.
    line: u64,
    /// That line's bytes, capped at what could still fit one answer.
    line_bytes: Vec<u8>,
    /// Whether the line is longer than `line_bytes` could hold — it cannot fit, so its exact
    /// length is not something this pass may learn.
    line_overflowed: bool,
    /// How many bytes of a line could still reach the answer.
    cap: usize,
    /// Set once a ceiling or `lineCount` is spent: the rest of the file is counted, not read.
    closed: bool,
    /// How many lines of the file ended with a newline.
    terminated: u64,
    /// The last byte of the file, which is how "a last line without a newline" is known.
    last_byte: Option<u8>,
    /// The ceiling that ended the answer, once one did.
    ceiling: Option<ReadCeiling>,
}

impl LineCollector {
    fn new(window: LineWindow, limits: ReadLimits) -> Self {
        Self {
            window,
            limits,
            rendered: String::new(),
            rendered_chars: 0,
            rendered_billed: 0,
            carried: 0,
            end: None,
            cut_line: false,
            line: 1,
            line_bytes: Vec::new(),
            line_overflowed: false,
            cap: line_cap(limits),
            closed: false,
            terminated: 0,
            last_byte: None,
            ceiling: None,
        }
    }

    /// What the answer has spent so far.
    fn usage(&self) -> AnswerUsage {
        AnswerUsage {
            chars: self.rendered_chars,
            bytes: self.rendered.len() as u64,
            billed: self.rendered_billed,
        }
    }

    /// Whether this line is a candidate for the answer at all.
    fn wants(&self, line: u64) -> bool {
        if self.closed || line < self.window.start {
            return false;
        }
        match self.window.count {
            Some(count) => self.carried < count,
            None => true,
        }
    }

    /// Takes bytes of the line the cursor is on.
    fn absorb(&mut self, bytes: &[u8]) {
        if let Some(last) = bytes.last() {
            self.last_byte = Some(*last);
        }
        if self.line_overflowed || !self.wants(self.line) {
            return;
        }
        let room = self.cap.saturating_sub(self.line_bytes.len());
        if bytes.len() > room {
            self.line_bytes.extend_from_slice(&bytes[..room]);
            self.line_overflowed = true;
        } else {
            self.line_bytes.extend_from_slice(bytes);
        }
    }

    /// Closes the line the cursor is on. `terminated` says whether a newline ended it: the last
    /// line of a file that does not end with one is still a line, and still has its number.
    fn end_line(&mut self, terminated: bool) {
        if terminated {
            self.terminated += 1;
            // The terminator is a byte of the file too, and whether the file ends with one is
            // what decides how many lines it has: `absorb` only ever sees a line's content.
            self.last_byte = Some(b'\n');
        }
        let line = self.line;
        if self.wants(line) {
            self.carry(line);
        }
        self.line_bytes.clear();
        self.line_overflowed = false;
        if terminated {
            self.line += 1;
        }
    }

    /// Renders one complete line, or identifies the first scalar of that line that
    /// would exceed a bound. Only the first line may be delivered partially.
    fn carry(&mut self, line: u64) {
        let prefix = format!("{line}{}", LINE_PREFIX_ARROW);
        let separator = usize::from(self.carried > 0);
        // Budget the decoded text. Invalid sequences can expand, so counting or cutting
        // the original bytes would let replacements run past the token and byte limits.
        let text = String::from_utf8_lossy(&self.line_bytes);
        let used = self.usage();
        let overhead = AnswerUsage {
            chars: used.chars + (separator + prefix.chars().count()) as u64,
            bytes: used.bytes + (separator + prefix.len()) as u64,
            billed: used.billed + separator as u64 + billed_bytes_of(&prefix),
        };
        let full = AnswerUsage {
            chars: overhead.chars + text.chars().count() as u64,
            bytes: overhead.bytes + text.len() as u64,
            billed: overhead.billed + billed_bytes_of(&text),
        };
        let (text, usage) =
            if !self.line_overflowed && ReadCeiling::exceeded(full, self.limits).is_none() {
                (&text[..], full)
            } else {
                // The rejected line determines attribution: its character widths decide
                // which remaining balance runs out first. The capped buffer includes enough
                // source bytes to cross a bound even when the full line was not buffered.
                let mut usage = overhead;
                let mut keep = 0;
                self.ceiling = ReadCeiling::exceeded(overhead, self.limits).or_else(|| {
                    text.chars().find_map(|ch| {
                        let next = AnswerUsage {
                            chars: usage.chars + 1,
                            bytes: usage.bytes + ch.len_utf8() as u64,
                            billed: usage.billed + billed_bytes(ch),
                        };
                        if let Some(ceiling) = ReadCeiling::exceeded(next, self.limits) {
                            return Some(ceiling);
                        }
                        usage = next;
                        keep += ch.len_utf8();
                        None
                    })
                });
                debug_assert!(
                    self.ceiling.is_some(),
                    "a rejected line must exceed a bound"
                );
                self.closed = true;
                if self.carried > 0 {
                    return;
                }
                self.cut_line = true;
                (&text[..keep], usage)
            };
        if separator > 0 {
            self.rendered.push('\n');
        }
        self.rendered.push_str(&prefix);
        self.rendered.push_str(text);
        self.rendered_chars = usage.chars;
        self.rendered_billed = usage.billed;
        self.carried += 1;
        self.end = Some(line);
    }

    /// Whether the file's last line has no newline of its own.
    fn ends_mid_line(&self) -> bool {
        self.last_byte.is_some_and(|byte| byte != b'\n')
    }

    fn finish(self, size: u64) -> LineRead {
        let total = self.terminated + u64::from(self.ends_mid_line());
        let eof = match self.end {
            Some(end) => end >= total,
            None => true,
        };
        let usage = self.usage();
        LineRead {
            text: self.rendered,
            start: self.window.start,
            end: self.end,
            lines: self.carried,
            total,
            eof,
            cut_line: self.cut_line,
            size,
            usage,
            ceiling: self.ceiling,
        }
    }
}

/// What the answer's line prefix looks like: `{line}→{text}`, with U+2192 for the arrow and no
/// padding. Padding would indent every line by the width of the file's largest line number, and
/// a caller copying a line out of the answer would carry the spaces with it.
const LINE_PREFIX_ARROW: &str = "\u{2192}";

/// The most bytes one line's own text could reach the answer with, under every ceiling that
/// bounds it.
///
/// A line longer than this cannot fit whatever it says, so holding more of it than this is
/// holding a line to learn something already known — and a 32 MiB file with no newline in it is
/// one line. The slack of one character is what lets the cut be backed off to a character
/// boundary instead of stopping at a ceiling it could not land on.
fn line_cap(limits: ReadLimits) -> usize {
    let by_chars = limits.max_chars.saturating_mul(UTF8_MAX_BYTES as u64);
    let by_tokens = limits.max_tokens.saturating_mul(BYTES_PER_TOKEN);
    by_chars.min(by_tokens).min(DEFAULT_READ_LIMIT) as usize + UTF8_MAX_BYTES
}

/// Reads one line-addressed window of `path`, bounded by the ceilings its descriptor declares.
///
/// The pass covers the whole file even when the window is a small one, because the answer
/// states `totalLines` — the number a reader needs to know how much is left. Memory stays
/// bounded, so this is a scan and not a read into memory; a page of a very long file therefore
/// costs a scan of that file, which is the price of the line count the answer promises.
fn read_lines(path: &Path, window: LineWindow, limits: ReadLimits) -> std::io::Result<LineRead> {
    let mut file = std::fs::File::open(path)?;
    let size = file.metadata()?.len();
    let mut collector = LineCollector::new(window, limits);
    let mut buffer = vec![0u8; READ_BUFFER_BYTES];
    loop {
        let read = match file.read(&mut buffer) {
            Ok(0) => break,
            Ok(read) => read,
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error),
        };
        let mut offset = 0;
        while offset < read {
            match buffer[offset..read].iter().position(|byte| *byte == b'\n') {
                Some(at) => {
                    collector.absorb(&buffer[offset..offset + at]);
                    collector.end_line(true);
                    offset += at + 1;
                }
                None => {
                    collector.absorb(&buffer[offset..read]);
                    offset = read;
                }
            }
        }
    }
    // A file whose last byte is not a newline ends with a line all the same.
    if size > 0 && collector.ends_mid_line() {
        collector.end_line(false);
    }
    Ok(collector.finish(size))
}

/// The answer for a file whose bytes are a picture (B12/F14, W8/P3).
///
/// Two facts are recorded separately on purpose: the file's own digest (`sha256`) and the
/// digest of the bytes an image part would carry (`wireSha256`). For the four formats the
/// wire takes as-is the two are equal — and stating both is the difference between "no
/// conversion happened" and "nobody checked". Nothing is claimed about delivery here: the
/// model's declared capability is not a tool's business, so `visionBasis` says what *can*
/// be carried and the loop says what was.
///
/// `asked` is the text window the caller named, and it is recorded **only when it was not
/// the answer**: a picture is delivered whole, so an answer that quietly honoured a line
/// window would have answered with something that is neither the picture nor text.
fn image_answer(
    source: &str,
    mime: &str,
    bytes: &[u8],
    total: u64,
    asked: Option<LineWindow>,
    dimensions: Option<(u32, u32)>,
) -> ToolExecution {
    let sha256 = sha256_digest(bytes);
    let fact = ToolMediaFact {
        kind: "image".to_string(),
        source: source.to_string(),
        mime: mime.to_string(),
        sha256: sha256.clone(),
        bytes: bytes.len() as u64,
        // Equal to the file's own digest because nothing is converted: the bytes go on the
        // wire exactly as they were read.
        wire_sha256: Some(sha256),
        wire_bytes: Some(bytes.len() as u64),
        data_base64: Some(pet_kernel::base64::encode(bytes)),
        reason: None,
        wire_width: dimensions.map(|(width, _)| width),
        wire_height: dimensions.map(|(_, height)| height),
        reencode: None,
        vision_basis: VISION_BASIS_NATIVE.to_string(),
    };
    let mut summary = format!(
        "read {source}: a {} image, {} byte(s). The bytes are a picture, not text, so they are not the answer's payload — they travel as an image part when the model accepts images (sha256 of the file {})",
        fact.mime, fact.bytes, fact.sha256
    );
    if let Some(window) = asked {
        summary.push_str(&format!(
            " `lineCount`/`startLine` address text and were not applied to it (you asked for \
             {} line(s) from line {}): a picture is delivered whole, so the whole file was read.",
            window
                .count
                .map(|count| count.to_string())
                .unwrap_or_else(|| "all".to_string()),
            window.start
        ));
    }
    let mut details = json!({
        "path": source,
        "offset": 0,
        "bytesRead": fact.bytes,
        "totalBytes": total,
        "eof": true,
        "nextOffset": Value::Null,
        TOOL_MEDIA_KEY: [fact],
    });
    if let Some((width, height)) = dimensions {
        // The size the header states, next to the byte count: two different facts about the
        // same picture, and the one that decides whether an endpoint will take it.
        details["dimensions"] = json!({"width": width, "height": height});
    }
    // `output: None`, deliberately: `succeeded()` with an empty payload would store a
    // zero-byte blob, and the context layer prefers a result's blob over its summary — the
    // model would then be answered with nothing at all instead of this sentence.
    ToolExecution {
        outcome: Outcome::Succeeded,
        summary,
        output: None,
        output_digest: None,
        exit_code: None,
        error_class: None,
        truncated: false,
        execution_quiescent: true,
        side_effect_started: false,
        details: Some(details),
    }
}

/// The answer for a picture that had to become a copy before it could travel.
///
/// Three things this sentence has to say, because a model that reads pixels off an image can
/// be wrong about every one of them: the copy is smaller than the file, it is a re-encode and
/// not the original, and both digests are stated so a later reader can tell them apart. The
/// numbers that decided it are named — a budget with no value beside it is not actionable.
fn scaled_image_answer(
    source: &str,
    sent: &pet_kernel::media::SentImage,
    file_bytes: u64,
    file_sha256: &str,
    asked: Option<LineWindow>,
) -> ToolExecution {
    let original = sent
        .original
        .or(sent.sent)
        .unwrap_or(pet_kernel::media::ImageSize::new(0, 0));
    let after = sent.sent.unwrap_or(original);
    let wire_sha256 = sha256_digest(&sent.bytes);
    let record = sent.reencode_record(file_bytes, file_sha256);
    let quality = match sent.reencode.and_then(|reencode| reencode.jpeg_quality) {
        Some(quality) => format!(" as a JPEG at quality {quality}"),
        None => " in its own format".to_string(),
    };
    let why = if original.longest_edge() > pet_kernel::media::MAX_IMAGE_EDGE {
        format!(
            "its longest edge ({}) is over the {} pixel budget",
            original.longest_edge(),
            pet_kernel::media::MAX_IMAGE_EDGE
        )
    } else {
        format!(
            "{} byte(s) of base64 are over the {} byte budget",
            pet_kernel::media::base64_len(file_bytes),
            pet_kernel::media::MAX_BASE64_BYTES
        )
    };
    let alpha = match sent.reencode {
        Some(reencode) if reencode.alpha_flattened => {
            "; its transparency was flattened onto white, because a JPEG copy has no alpha channel"
        }
        _ => "",
    };
    let fact = ToolMediaFact {
        kind: "image".to_string(),
        source: source.to_string(),
        mime: sent.mime.to_string(),
        sha256: file_sha256.to_string(),
        bytes: file_bytes,
        wire_sha256: Some(wire_sha256.clone()),
        wire_bytes: Some(sent.bytes.len() as u64),
        data_base64: Some(pet_kernel::base64::encode(&sent.bytes)),
        reason: None,
        wire_width: sent.sent.map(|size| size.width),
        wire_height: sent.sent.map(|size| size.height),
        reencode: record,
        vision_basis: VISION_BASIS_NATIVE.to_string(),
    };
    let mut summary = format!(
        "read {source}: a {source_mime} image, {file_bytes} byte(s), {original} pixels — {why}, so it was re-encoded{quality} to a {after} {mime} copy of {} byte(s). The copy is not the original file: sha256 of the file is {file_sha256}, sha256 of what travels is {wire_sha256}{alpha}. It travels as an image part when the model accepts images",
        sent.bytes.len(),
        source_mime = sent.source_mime,
        mime = sent.mime,
    );
    if let Some(window) = asked {
        summary.push_str(&format!(
            " (and `lineCount`/`startLine` do not apply to it: you asked for {} line(s) from \
             line {}, and a picture is delivered whole)",
            window
                .count
                .map(|count| count.to_string())
                .unwrap_or_else(|| "all".to_string()),
            window.start
        ));
    }
    summary.push('.');
    let mut details = json!({
        "path": source,
        "offset": 0,
        "bytesRead": file_bytes,
        "totalBytes": file_bytes,
        "eof": true,
        "nextOffset": Value::Null,
        TOOL_MEDIA_KEY: [fact],
    });
    // Two sizes, because they are two facts: the file the user has, and the copy the model
    // is looking at. Collapsing them is how a model reads a coordinate off the wrong grid.
    details["dimensions"] = json!({"width": original.width, "height": original.height});
    details["wireDimensions"] = json!({"width": after.width, "height": after.height});
    ToolExecution {
        outcome: Outcome::Succeeded,
        summary,
        output: None,
        output_digest: None,
        exit_code: None,
        error_class: None,
        truncated: false,
        execution_quiescent: true,
        side_effect_started: false,
        details: Some(details),
    }
}

/// The answer for a picture too large to travel: named, and nothing handed over.
///
/// The alternative — the raw bytes as text — is how a model ends up writing its own PNG
/// decoder. The fact still travels, with `visionBasis: none` and a reason, so the turn's
/// record and the placeholder the model reads both name the file that was not sent.
fn picture_not_sent_answer(
    source: &str,
    mime: &str,
    size: u64,
    digest: &str,
    dimensions: Option<(u32, u32)>,
    verdict: Option<String>,
) -> ToolExecution {
    let limit = pet_kernel::media::MAX_PICTURE_BYTES;
    // Whichever ceiling was hit — bytes on disk, pixels in the header, or bytes of base64
    // after an attempt to shrink it. "Too big" without saying which one, and what size would
    // be accepted, is a sentence the user cannot act on.
    let reason = verdict.unwrap_or_else(|| {
        format!("the file is {size} byte(s), over the {limit} byte limit one picture may carry")
    });
    let fact = ToolMediaFact {
        kind: "image".to_string(),
        source: source.to_string(),
        mime: mime.to_string(),
        sha256: digest.to_string(),
        bytes: size,
        wire_sha256: None,
        wire_bytes: None,
        data_base64: None,
        reason: Some(format!("{reason}; it was not sent")),
        wire_width: None,
        wire_height: None,
        reencode: None,
        vision_basis: VISION_BASIS_NONE.to_string(),
    };
    let summary = format!(
        "read {source}: a {mime} image, {size} byte(s) — {reason}, so it was not sent as an image. Its bytes are a picture, not text, so no window of them is an answer: do not try to read it in pieces; ask for a smaller copy of the picture instead."
    );
    let mut details = json!({
        "path": source,
        "offset": 0,
        "bytesRead": 0,
        "totalBytes": size,
        "eof": true,
        "nextOffset": Value::Null,
        TOOL_MEDIA_KEY: [fact],
    });
    if let Some((width, height)) = dimensions {
        details["dimensions"] = json!({"width": width, "height": height});
    }
    ToolExecution {
        outcome: Outcome::Succeeded,
        summary,
        output: None,
        output_digest: None,
        exit_code: None,
        error_class: None,
        truncated: false,
        execution_quiescent: true,
        side_effect_started: false,
        details: Some(details),
    }
}

/// What a read of a picture answers, decided from the **file** rather than from the window.
///
/// A picture travels whole or the answer says it was not sent; there is no third answer. The
/// window the caller asked for is honoured as a *statement* — it is named in the summary —
/// never as a slice, because a slice of a PNG is neither the picture nor text. That is also why
/// nothing here depends on the text window: the file is read whole whatever was asked for, so a
/// narrowed read can never be the reason a picture arrived as bytes.
///
/// The three budgets — bytes on disk, pixels in the header, bytes of base64 on the wire — are
/// judged by `pet_kernel::media::scale_image`, which is the same function the submission path
/// uses. That is the point: a screenshot a tool reads and a screenshot a user drags in reach
/// the same endpoint, so a rule enforced on only one of them is not a rule (W21 / audit 3-06).
fn picture_answer(
    path: &Path,
    source: &str,
    mime: &str,
    size: u64,
    asked: Option<LineWindow>,
) -> ToolExecution {
    let dimensions = picture_head(path)
        .as_deref()
        .and_then(pet_kernel::media::image_dimensions);
    // The file ceiling is about reading at all: a file over it is never held in memory, so
    // its digest comes from a bounded pass and the answer says which ceiling it hit.
    if size > pet_kernel::media::MAX_PICTURE_BYTES {
        return match read_bounded(path) {
            Ok(facts) => {
                picture_not_sent_answer(source, mime, facts.size, &facts.digest, dimensions, None)
            }
            Err(error) => read_failed(error),
        };
    }
    let whole = match read_whole_file(path, size) {
        Ok(whole) => whole,
        Err(error) => return read_failed(error),
    };
    match pet_kernel::media::scale_image(&whole) {
        Ok(sent) if sent.reencode.is_none() => {
            image_answer(source, sent.mime, &whole, size, asked, dimensions)
        }
        Ok(sent) => {
            let digest = sha256_digest(&whole);
            scaled_image_answer(source, &sent, size, &digest, asked)
        }
        // Nothing could be made to fit: the bytes are not a picture we decode, or they are
        // too many pixels to unpack at all. The refusal names the ceiling and the size, so
        // the user has something to do about it instead of a dead end.
        Err(refusal) => picture_not_sent_answer(
            source,
            mime,
            size,
            &sha256_digest(&whole),
            dimensions,
            Some(refusal.reason(size)),
        ),
    }
}

/// The whole file, for the read path that answers with bytes rather than with lines.
///
/// The ceiling is checked by the caller (`MAX_PICTURE_BYTES`), so this is bounded by that
/// number: a file larger than one picture may be is never held here.
fn read_whole_file(path: &Path, size: u64) -> std::io::Result<Vec<u8>> {
    let mut file = std::fs::File::open(path)?;
    let mut bytes = Vec::with_capacity(size as usize);
    file.read_to_end(&mut bytes)?;
    Ok(bytes)
}

/// Whether the *file* is a picture, from its own first bytes.
///
/// The window is not the question: `fs.read {"path": "plate.png"}` reads bytes that are neither
/// text nor a picture, and a caller asking for one narrow line of a PNG must still be answered
/// with the picture — deciding from the window's bytes is how the picture vanished exactly when
/// a caller asked for a small window (W8/P3). The head is read separately, so the answer does
/// not depend on where the window starts.
fn sniff_picture_mime(path: &Path) -> Option<&'static str> {
    let head = picture_head(path)?;
    pet_kernel::media::sniff_image_mime(&head)
}

/// How many bytes of a picture's head are read to name its format **and** measure it.
///
/// A PNG answers in 24 bytes. A JPEG's frame header normally follows one or two short segments,
/// but EXIF and colour profiles can sit in front of it, so this is generous — and still
/// bounded: a header is not a reason to read a 10 MiB screenshot into memory.
const PICTURE_HEAD_BYTES: usize = 64 * 1024;

/// The first [`PICTURE_HEAD_BYTES`] of a file, or `None` when it cannot be read at all.
fn picture_head(path: &Path) -> Option<Vec<u8>> {
    let mut buffer = vec![0u8; PICTURE_HEAD_BYTES];
    let mut file = std::fs::File::open(path).ok()?;
    let mut filled = 0usize;
    while filled < buffer.len() {
        match file.read(&mut buffer[filled..]) {
            Ok(0) => break,
            Ok(read) => filled += read,
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => return None,
        }
    }
    buffer.truncate(filled);
    Some(buffer)
}

/// A read that could not be performed, in the same shape the text path uses.
fn read_failed(error: std::io::Error) -> ToolExecution {
    let class = if error.kind() == std::io::ErrorKind::NotFound {
        ErrorClass::NotFound
    } else {
        ErrorClass::ExternalError
    };
    ToolExecution {
        outcome: Outcome::Failed,
        summary: format!("read failed: {error}"),
        output: None,
        output_digest: None,
        exit_code: None,
        error_class: Some(class),
        truncated: false,
        execution_quiescent: true,
        side_effect_started: false,
        details: None,
    }
}

/// The length the UTF-8 lead byte announces. A byte that announces nothing is one byte, so
/// a window over bytes that are not UTF-8 still advances.
fn utf8_sequence_len(lead: u8) -> usize {
    match lead {
        0x00..=0x7f => 1,
        0xc0..=0xdf => 2,
        0xe0..=0xef => 3,
        0xf0..=0xf7 => 4,
        _ => 1,
    }
}

/// The window one `fs.read` call asked for, or the refusal that names what it read wrong.
///
/// The vocabulary is **lines, and only lines**. `offset`/`limit` are not quietly accepted as a
/// second dialect of the same request: two windows in one tool means the answer's numbers mean
/// one thing when the caller used one spelling and another when it used the other, and a model
/// that learned the byte spelling would keep using a unit it cannot see. They are refused with
/// the names to use instead.
fn read_line_window(arguments: &Value) -> Result<LineWindow, ToolError> {
    for (retired, replacement) in [("offset", "startLine"), ("limit", "lineCount")] {
        if arguments.get(retired).is_some_and(|value| !value.is_null()) {
            return Err(ToolError::invalid_input(format!(
                "`{retired}` is not an argument of fs.read: this window is addressed in lines, \
                 so pass `{replacement}` instead — `startLine` is the 1-based line the answer \
                 starts at and `lineCount` is how many lines it may carry (the answer's \
                 `nextStartLine` is the value to continue from)"
            )));
        }
    }
    let start = match arguments.get("startLine") {
        None | Some(Value::Null) => 1,
        Some(value) => {
            let start = value.as_u64().ok_or_else(|| {
                ToolError::invalid_input(format!(
                    "startLine must be an integer of 1 or more (got {value}): it is the 1-based \
                     line number the answer starts at, and the answer's nextStartLine is the \
                     value to continue from"
                ))
            })?;
            if start == 0 {
                return Err(ToolError::invalid_input(
                    "startLine must be 1 or more: lines are counted from 1, and an answer that \
                     started at line 0 would have to name a line the file does not have"
                        .to_string(),
                ));
            }
            start
        }
    };
    let count = match arguments.get("lineCount") {
        None | Some(Value::Null) => None,
        Some(value) => {
            let count = value.as_u64().ok_or_else(|| {
                ToolError::invalid_input(format!(
                    "lineCount must be an integer of 1 or more (got {value}): it is how many \
                     lines one answer may carry, and the answer's own ceilings (characters and \
                     estimated tokens) still bound it"
                ))
            })?;
            if count == 0 {
                return Err(ToolError::invalid_input(
                    "lineCount must be 1 or more: a window of no lines answers with nothing and \
                     cannot be continued from"
                        .to_string(),
                ));
            }
            Some(count)
        }
    };
    Ok(LineWindow { start, count })
}

fn target_from(observation: &TargetObservation) -> ToolTarget {
    // `present` is a *version* claim, not an existence claim: `durability.md` §3.4
    // types `targetVersion` as a sha256 digest whenever `versionState` is present,
    // and the store enforces it before the `tool_call` can be written. A directory
    // and a resolved executable path have no content digest, so their calls omit
    // `versionState` instead of claiming a version the exec-point recheck could
    // never honour. The observed path still travels in `normalizedTarget`.
    let version_digest = observation
        .version
        .as_deref()
        .filter(|version| is_digest(version))
        .map(str::to_string);
    let (version_state, target_version) = match observation.version_state {
        // The contract's own table: `absent` and `unknown` are spelled with a null
        // version, and `unknown` still tells the permission layer that this target
        // must not be treated as a safe overwrite.
        VersionState::Absent => (Some(VersionState::Absent), Some(None)),
        VersionState::Unknown => (Some(VersionState::Unknown), Some(None)),
        // `present` needs the digest that makes it a version claim; without one
        // (a directory, a resolved program path) nothing is claimed at all.
        VersionState::Present => match version_digest {
            Some(digest) => (Some(VersionState::Present), Some(Some(digest))),
            None => (None, None),
        },
    };
    ToolTarget {
        target_kind: observation.target_kind,
        normalized_target: Some(observation.normalized.clone()),
        version_state,
        target_version,
    }
}

/// An execution that ran and did not produce what was asked.
///
/// Distinct from [`ToolExecution::not_started`]: the caller can see that the work was
/// *attempted* (a request went out, a file was looked for), which is what makes a network
/// failure different from a malformed argument. `side_effect_started` says which one happened.
pub(crate) fn failed_execution(
    class: ErrorClass,
    summary: impl Into<String>,
    side_effect_started: bool,
) -> ToolExecution {
    ToolExecution {
        outcome: Outcome::Failed,
        summary: summary.into(),
        output: None,
        output_digest: None,
        exit_code: None,
        error_class: Some(class),
        truncated: false,
        execution_quiescent: true,
        side_effect_started,
        details: None,
    }
}

fn build_prepared(
    descriptor: &ToolDescriptor,
    operation_id: String,
    arguments: &Value,
    observation: TargetObservation,
    exec: Option<ExecShape>,
) -> Result<PreparedCall, ToolError> {
    let arguments_digest = payload_digest(arguments)
        .map_err(|error| ToolError::invalid_input(format!("arguments: {error}")))?;
    Ok(PreparedCall {
        operation_id,
        tool_name: descriptor.name.clone(),
        tool_implementation_version: descriptor.implementation_version.clone(),
        arguments: arguments.clone(),
        arguments_digest,
        target: target_from(&observation),
        observation: Some(observation),
        exec,
        // Declared by the tool that asks (see `ask.rs`); everything else has nothing to ask.
        question: None,
    })
}

fn operation_id(ctx: &ToolContext) -> Result<String, ToolError> {
    ctx.identity
        .operation_id
        .clone()
        .ok_or_else(|| ToolError::internal("the operation id must be bound before prepare"))
}

/// Room kept for the line that says an answer was cut at its budget.
const ANSWER_TRAILER_RESERVE_BYTES: usize = 320;

/// Assembles an answer line by line inside the byte budget its descriptor declares.
///
/// `max_output_bytes` is a promise about *this answer*: a tool that joins every entry and
/// leaves the cutting to the context layer delivers something it never promised, and the
/// truncation the caller sees is one the tool never stated. The budget is enforced here,
/// by UTF-8 bytes, with room kept for the trailer that says what was left out.
pub(crate) struct AnswerBudget {
    limit: usize,
    used: usize,
}

impl AnswerBudget {
    pub(crate) fn new(limit: usize) -> AnswerBudget {
        AnswerBudget { limit, used: 0 }
    }

    pub(crate) fn limit(&self) -> usize {
        self.limit
    }

    /// Adds `line` if it still fits — including the trailer's reserve — and says whether
    /// it did. A line that does not fit is not added and the budget stays used up.
    pub(crate) fn take(&mut self, line: &str) -> bool {
        let cost = line.len() + 1;
        if self.used + cost + ANSWER_TRAILER_RESERVE_BYTES > self.limit {
            return false;
        }
        self.used += cost;
        true
    }

    /// Adds as much of the **head** of `text` as still fits, cut on a character boundary, and
    /// returns how many bytes were taken (0 when not even one character fits).
    ///
    /// `take` refuses a whole line that does not fit, which is right for a list of entries and
    /// wrong for a document: text that arrives as one long line (a collapsed page, a single
    /// paragraph) would be dropped whole, so the caller would hand over a header and none of the
    /// page. A prefix plus the statement of how to read on is the honest cut.
    pub(crate) fn take_prefix(&mut self, text: &str) -> usize {
        let room = self
            .limit
            .saturating_sub(self.used + ANSWER_TRAILER_RESERVE_BYTES + 1);
        if room == 0 {
            return 0;
        }
        let mut end = room.min(text.len());
        while end > 0 && !text.is_char_boundary(end) {
            end -= 1;
        }
        if end == 0 {
            return 0;
        }
        self.used += end + 1;
        end
    }
}

// ---------------------------------------------------------------------------
// fs.read
// ---------------------------------------------------------------------------

#[derive(Default)]
pub struct FsRead {
    /// The ceilings this instance cuts at. They are per-instance because the host may declare
    /// its own pair through the launch declaration (`readLimits`), the same channel every other
    /// capability switch arrives on.
    limits: ReadLimits,
}

impl FsRead {
    pub fn with_limits(limits: ReadLimits) -> FsRead {
        FsRead { limits }
    }
}

impl Tool for FsRead {
    fn descriptor(&self) -> ToolDescriptor {
        let limits = self.limits;
        ToolDescriptor {
            name: "fs.read".to_string(),
            implementation_version: FS_READ_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 5_000,
            // The byte backstop, not the ceiling: `DEFAULT_READ_LIMIT` is what would stop an
            // answer the two declared ceilings had already bounded, and stating it here keeps the
            // declared number and the enforced one the same constant.
            max_output_bytes: DEFAULT_READ_LIMIT,
            approval_requirement: ApprovalRequirement::None,
            description: format!(
                "Read a workspace file by lines, one window/call. `startLine` (1-based, default \
                 1) and `lineCount` (default: as ceilings hold, to EOF) choose it. Lines \
                 prefixed `{{line}}→{{text}}` (U+2192, unpadded); prefix is **not** in file — \
                 `fs.edit` `oldText` is text after arrow. One answer capped by {max_chars} \
                 characters or ~{max_tokens} estimated tokens, whichever first. Tokens are an **estimate** \
                 by character class (no real tokenizer): ASCII 1/4, others 1.25 — same as \
                 context charges — written `~`, never measured. Chars bound English, tokens \
                 Chinese. The {backstop}-byte descriptor ceiling is a **backstop**, not a limit \
                 (long line can't hold excess memory). Window reports `startLine`, `endLine`, \
                 `linesReturned`, `totalLines`, `eof`, `charsReturned`, `estimatedTokens`, \
                 ceilings, `limitHit`, real `nextStartLine`, and `continuation` (next call). \
                 Truncation never silent: stopped answers state lines carried, which, total, \
                 ceiling hit, continuing `startLine`. A line over both ceilings is cut on a char \
                 boundary (never halved) and said so. Repeating unchanged-file request returns \
                 revision, size, line count, read count instead of text. `offset`/`limit` \
                 refused with names to use. Pictures (PNG/JPEG/GIF/WebP) return whole ignoring \
                 window; oversized pictures named not sent with reason, never bytes.",
                max_chars = limits.max_chars,
                max_tokens = limits.max_tokens,
                backstop = DEFAULT_READ_LIMIT,
            ),
            parameters: json!({
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string", "description": PATH_PARAM_DESCRIPTION},
                    "startLine": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "1-based first line; default 1. Previous `nextStartLine` \
                                        continues where it ended."
                    },
                    "lineCount": {
                        "type": "integer",
                        "minimum": 1,
                        "description": format!(
                            "Max lines to return; default as many as fit ({} chars or ~{} \
                             estimated tokens) to EOF; follow `nextStartLine` to read whole. \
                             Over-long lines cut inside and said so. Pictures return whole.",
                            limits.max_chars, limits.max_tokens
                        )
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let path = absolute_argument(arguments, "path", ctx)?;
        // The permission layer denies a read outside the workspace (`HG-READ-SCOPE`);
        // refusing here as well is what makes the refusal *diagnosable*: the model is
        // told the path is outside the fence, so it can stop instead of retrying the
        // same call with another spelling.
        ensure_inside_workspace(&path, ctx)?;
        // The window is validated here, not in the execution: a shape the schema forbids
        // must be a refusal before the target is observed, and the refusal names the field
        // instead of silently reading from line 1. `execute` reads the same two fields
        // through this same function, so what was authorized is what is read.
        read_line_window(arguments)?;
        let observation = observe_file(&path);
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let Some(observation) = &prepared.observation else {
            return Ok(RecheckOutcome::mismatch(MismatchClass::PathReplaced));
        };
        let now = observe_file(&observation.normalized);
        if now.version_state != observation.version_state {
            return Ok(RecheckOutcome::mismatch(
                if now.version_state == VersionState::Present {
                    MismatchClass::TargetCreated
                } else {
                    MismatchClass::TargetRemoved
                },
            ));
        }
        Ok(RecheckOutcome {
            matched: now.version == observation.version,
            mismatch_class: if now.version == observation.version {
                None
            } else {
                Some(MismatchClass::ContentChanged)
            },
            observed_version: now.version,
        })
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let Some(observation) = &prepared.observation else {
                return ToolExecution::not_started(ErrorClass::InvalidInput, "no target observed");
            };
            let ceiling = self.descriptor().max_output_bytes;
            let window = match read_line_window(&prepared.arguments) {
                Ok(window) => window,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            let path = Path::new(&observation.normalized);
            // A picture is data, not text (B12/F14) — and a picture is delivered whole
            // (W8/P3). `startLine`/`lineCount` address *text*: line 7 of a PNG is neither the
            // picture nor text, so honouring the window would silently turn "the model saw the
            // picture" into "the model got mojibake", with no sentence saying the picture was
            // not sent — which is exactly how a real run ended with the model writing its own
            // PNG decoder. So the decision comes from the file's own head, whichever window was
            // asked for, and `picture_answer` states what it did. Nothing below reads the file
            // through the text window: a narrowed read must never be the reason a picture
            // arrived as bytes.
            if let Some(mime) = sniff_picture_mime(path) {
                let size = match std::fs::metadata(path) {
                    Ok(metadata) => metadata.len(),
                    Err(error) => return read_failed(error),
                };
                let asked = window.narrows_the_whole_file().then_some(window);
                return picture_answer(path, &observation.normalized, mime, size, asked);
            }
            match read_lines(path, window, self.limits) {
                Ok(read) => {
                    // `truncated` means the model has not seen the whole file: either a line
                    // remains (a window that reaches the end completes the read, one that does
                    // not says so and names where to continue), or the last line carried was cut
                    // inside itself. `read.eof` alone would miss the second case.
                    let truncated = !read.eof || read.cut_line;
                    // The revision is the *whole* file's digest, which `prepare` observed and
                    // the exec-point recheck proved unchanged — `fs.edit` compares against it
                    // to catch a change made after this read, and a digest of a window would
                    // make a rewrite of the tail look like a different file. Recomputing it
                    // here would turn every page of a long file into a full pass.
                    if let Some(revision) = observation.version.clone() {
                        if let Some(repeat) = repeat_read::record(
                            &ctx,
                            prepared,
                            observation,
                            revision,
                            &read,
                            self.limits,
                            truncated,
                        ) {
                            return repeat;
                        }
                    }
                    let next = read.next_start();
                    let details = json!({
                        "path": observation.normalized,
                        "startLine": read.start,
                        "endLine": read.end,
                        "linesReturned": read.lines,
                        "totalLines": read.total,
                        "totalBytes": read.size,
                        "eof": read.eof,
                        "lineCut": read.cut_line,
                        // The two ceilings this answer was cut by, and what it spent of each:
                        // numbers a caller can check against the text it received instead of
                        // trusting a sentence, and the same spelling the descriptor uses.
                        "maxChars": self.limits.max_chars,
                        "maxTokens": self.limits.max_tokens,
                        "maxOutputBytes": ceiling,
                        "charsReturned": read.usage.chars,
                        "estimatedTokens": read.usage.tokens(),
                        // `null` when the window stopped on a line the caller asked for
                        // (`lineCount`) or the file ended: a limit that did not fire is not
                        // reported as one that did.
                        "limitHit": read.ceiling.map(ReadCeiling::key),
                        "nextStartLine": next,
                        // The pointer as a call, so continuing needs no reconstruction of
                        // arguments: this is the same shape a model writes into `toolCalls`.
                        "continuation": next.map(|next| json!({
                            "tool": "fs.read",
                            "arguments": {
                                "path": observation.normalized,
                                "startLine": next,
                                "lineCount": window.count,
                            }
                        })),
                    });
                    let summary = line_read_summary(&read, &observation.normalized, self.limits);
                    let mut execution = if read.text.is_empty() {
                        // A window that carries no line — "startLine is past the end" — has
                        // nothing to hand over, and `succeeded()` with an empty payload stores
                        // a zero-byte blob, which the context layer prefers over the summary:
                        // the model would then be answered with nothing at all instead of the
                        // sentence that says where it asked and where the file ends.
                        ToolExecution {
                            output: None,
                            output_digest: None,
                            ..ToolExecution::succeeded(summary, Vec::new())
                        }
                    } else {
                        ToolExecution::succeeded(summary, read.text.into_bytes())
                    };
                    execution.truncated = truncated;
                    execution.side_effect_started = false;
                    execution.details = Some(details);
                    execution
                }
                Err(error) => read_failed(error),
            }
        })
    }
}

/// What one line window's answer says in words.
///
/// A truncated answer that only says "truncated" leaves the model with a file it cannot
/// address: what it needs is which lines it just got, how many the file has, **which ceiling
/// ended it** (a page of Chinese stops earlier than a page of English, and the reason has to
/// be in the answer or it reads as a tool that changes its mind), and the exact argument that
/// continues. All four are in the sentence, so the continuation is a call the model can make as
/// written (B06).
fn line_read_summary(read: &LineRead, source: &str, limits: ReadLimits) -> String {
    if read.lines == 0 {
        return if read.total == 0 {
            format!(
                "read 0 line(s) from {source}: the file is empty, so there is nothing at any \
                 startLine"
            )
        } else {
            format!(
                "read 0 line(s) from {source}: the file has {} line(s), so startLine={} is past \
                 its end — nothing after it remains to be read",
                read.total, read.start
            )
        };
    }
    let end = read.end.unwrap_or(read.start);
    let mut summary = format!(
        "read {} line(s) (lines {}..{end}) of {} from {source}",
        read.lines, read.start, read.total
    );
    match read.ceiling {
        Some(ceiling) if read.cut_line => summary.push_str(&format!(
            ": line {end} exceeds this answer's budget, so only {} of it are carried — \
             {} arrived first (its ceiling is {}) — and the rest of that line has no line \
             address, so read it another way if you need its tail",
            ceiling.spent(read.usage),
            ceiling.key(),
            ceiling.allowance(limits)
        )),
        Some(ceiling) => summary.push_str(&format!(
            ": this answer is cut at {}, because {} arrived first (its ceiling is {}) and line \
             {} did not fit",
            ceiling.spent(read.usage),
            ceiling.key(),
            ceiling.allowance(limits),
            end + 1
        )),
        None => {}
    }
    if let Some(next) = read.next_start() {
        summary.push_str(&format!(
            "; continue with fs.read startLine={next} ({} line(s) remain)",
            read.total.saturating_sub(end)
        ));
    }
    summary
}

// ---------------------------------------------------------------------------
// fs.list
// ---------------------------------------------------------------------------

pub struct FsList;

impl Tool for FsList {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "fs.list".to_string(),
            implementation_version: FS_LIST_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 5_000,
            max_output_bytes: DEFAULT_OUTPUT_LIMIT,
            approval_requirement: ApprovalRequirement::None,
            description: "List a directory's entries. Past max_output_bytes the answer states \
                          how many entries were omitted — a stated truncation."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["path"],
                "properties": {"path": {"type": "string", "description": PATH_PARAM_DESCRIPTION}}
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let path = absolute_argument(arguments, "path", ctx)?;
        // Listing is a read and takes the same fence; it is checked on the physical
        // path because a junction inside the workspace lists somewhere else.
        ensure_inside_workspace(&path, ctx)?;
        let observation = TargetObservation {
            normalized: path.clone(),
            target_kind: TargetKind::Directory,
            version_state: if Path::new(&path).is_dir() {
                VersionState::Present
            } else {
                VersionState::Absent
            },
            version: None,
            object_identity: Some(format!("dir:{path}")),
        };
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let Some(observation) = &prepared.observation else {
            return Ok(RecheckOutcome::mismatch(MismatchClass::PathReplaced));
        };
        let exists = Path::new(&observation.normalized).is_dir();
        Ok(RecheckOutcome {
            matched: exists == (observation.version_state == VersionState::Present),
            mismatch_class: None,
            observed_version: None,
        })
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        _ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let Some(observation) = &prepared.observation else {
                return ToolExecution::not_started(ErrorClass::InvalidInput, "no target observed");
            };
            let directory = PathBuf::from(&observation.normalized);
            let mut entries = Vec::new();
            match std::fs::read_dir(&directory) {
                Ok(read) => {
                    let mut unreadable_entries = 0usize;
                    for entry in read {
                        let entry = match entry {
                            Ok(entry) => entry,
                            Err(_) => {
                                // An entry the directory could not hand over is a hole in
                                // the listing, not an entry that is not there.
                                unreadable_entries += 1;
                                continue;
                            }
                        };
                        let name = entry.file_name().to_string_lossy().to_string();
                        let is_dir = match entry.file_type() {
                            Ok(kind) => kind.is_dir(),
                            Err(_) => {
                                unreadable_entries += 1;
                                continue;
                            }
                        };
                        entries.push(if is_dir { format!("{name}/") } else { name });
                    }
                    entries.sort();
                    // The descriptor's byte ceiling is this answer's ceiling, not the context
                    // layer's: entries are taken until the budget (with room for the trailer)
                    // is used up, and the trailer says how many were left out.
                    let mut budget = AnswerBudget::new(self.descriptor().max_output_bytes as usize);
                    let mut kept: Vec<String> = Vec::new();
                    let mut omitted = 0usize;
                    for (index, name) in entries.iter().enumerate() {
                        if !budget.take(name) {
                            omitted = entries.len() - index;
                            break;
                        }
                        kept.push(name.clone());
                    }
                    let mut body = kept.join("\n");
                    let mut summary =
                        format!("{} entries in {}", entries.len(), observation.normalized);
                    let mut truncated = false;
                    if omitted > 0 {
                        if !body.is_empty() {
                            body.push('\n');
                        }
                        body.push_str(&format!(
                            "[truncated: {omitted} more entr(y/ies); this answer is capped at \
                             {} byte(s) — list a subdirectory, or use fs.glob to pick the \
                             names you need]",
                            budget.limit()
                        ));
                        summary.push_str(&format!(
                            "; {} of {} entries were returned: the answer budget is {} byte(s)",
                            kept.len(),
                            entries.len(),
                            budget.limit()
                        ));
                        truncated = true;
                    }
                    if unreadable_entries > 0 {
                        truncated = true;
                        summary.push_str(&format!(
                            "; {unreadable_entries} entr(y/ies) could not be read, so this is \
                             not a complete listing"
                        ));
                    }
                    let mut execution = ToolExecution::succeeded(summary, body.into_bytes());
                    execution.truncated = truncated;
                    execution.side_effect_started = false;
                    execution
                }
                Err(error) => ToolExecution {
                    outcome: Outcome::Failed,
                    summary: format!("list failed: {error}"),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(if error.kind() == std::io::ErrorKind::NotFound {
                        ErrorClass::NotFound
                    } else {
                        ErrorClass::ExternalError
                    }),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: false,
                    details: None,
                },
            }
        })
    }
}

// ---------------------------------------------------------------------------
// fs.write
// ---------------------------------------------------------------------------

pub struct FsWrite;

impl Tool for FsWrite {
    fn rewind_targets(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        prepared
            .observation
            .clone()
            .map(|target| vec![target])
            .ok_or_else(|| ToolError::invalid_input("no write target observed"))
    }

    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "fs.write".to_string(),
            implementation_version: FS_WRITE_VERSION.to_string(),
            effect_class: EffectClass::Write,
            risk_level: RiskLevel::Medium,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 10_000,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::OnMutation,
            description: "Create or replace a file with text.".to_string(),
            parameters: json!({
                "type": "object",
                "required": ["path", "content"],
                "properties": {"path": {"type": "string", "description": PATH_PARAM_DESCRIPTION}, "content": {"type": "string"}}
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let path = absolute_argument(arguments, "path", ctx)?;
        arguments
            .get("content")
            .and_then(|value| value.as_str())
            .ok_or_else(|| ToolError::invalid_input("content must be a string"))?;
        let observation = observe_file(&path);
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let Some(observation) = &prepared.observation else {
            return Ok(RecheckOutcome::mismatch(MismatchClass::PathReplaced));
        };
        let now = observe_file(&observation.normalized);
        if observation.version_state == VersionState::Absent
            && now.version_state == VersionState::Present
        {
            return Ok(RecheckOutcome::mismatch(MismatchClass::TargetCreated));
        }
        if observation.version_state == VersionState::Present
            && now.version_state != VersionState::Present
        {
            return Ok(RecheckOutcome::mismatch(MismatchClass::TargetRemoved));
        }
        Ok(RecheckOutcome {
            matched: observation.version_state == VersionState::Absent
                || now.version == observation.version,
            mismatch_class: if observation.version_state == VersionState::Present
                && now.version != observation.version
            {
                Some(MismatchClass::ContentChanged)
            } else {
                None
            },
            observed_version: now.version,
        })
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let Some(observation) = &prepared.observation else {
                return ToolExecution::not_started(ErrorClass::InvalidInput, "no target observed");
            };
            let content = prepared
                .arguments
                .get("content")
                .and_then(|value| value.as_str())
                .unwrap_or("");
            let path = PathBuf::from(&observation.normalized);
            // Two revisions describe this write: `replaced` is what the file holds now and
            // is about to be overwritten; `read` is what this session saw when it read the
            // file. When they differ the file changed under the model, and a replace whose
            // answer said only "wrote N bytes" would lose those bytes without leaving a
            // fact on the record. `fs.edit` refuses the same change outright — its premise
            // is that `oldText` is still there — but a replace has no stale premise to
            // check, so it states what it replaced and the model decides what to do next.
            let read_revision =
                read_ledger::lookup(&ctx, &observation.normalized).map(|record| record.revision);
            let replaced_revision = observation.version.clone();
            let result = write_atomically(&path, content.as_bytes());
            match result {
                Ok(()) => {
                    let digest = sha256_digest(content.as_bytes());
                    // The content digest stays in the summary, where it belongs: the
                    // output of this tool is the `sha256:…` line the caller reads, and
                    // `output_digest` describes *that* (D4.5-A4). Overwriting it with the
                    // content digest made the field mean one thing on `fs.write` and
                    // another on every other tool, so no reader could use it.
                    let mut execution = ToolExecution::succeeded(
                        format!(
                            "wrote {} bytes to {} (sha256 {})",
                            content.len(),
                            observation.normalized,
                            &digest[7..19]
                        ),
                        digest.clone().into_bytes(),
                    ).with_details(json!({(pet_kernel::ports::REWIND_COMMITS_KEY): [
                        pet_kernel::ports::RewindCommit { path: observation.normalized.clone(), digest: Some(digest) }
                    ]}));
                    // The bytes on disk are now this session's own, so the ledger is
                    // rebound to them: a second write (or an edit) in the same turn
                    // must compare against what this turn wrote, not against a read
                    // that predates it. A successful write is itself an observation of
                    // the current content, so it also establishes the record for a file
                    // this session had not read before.
                    read_ledger::rebind(&ctx, &observation.normalized, content.as_bytes());
                    if let Some(read) = read_revision {
                        if replaced_revision.as_deref() != Some(read.as_str()) {
                            let replaced = match replaced_revision.as_deref() {
                                Some(revision) => short_digest(revision),
                                None => "absent".to_string(),
                            };
                            execution.summary.push_str(&format!(
                                "; the file had changed since this session read it (read {}, \
                                 replaced {}), so the version that was there was overwritten",
                                short_digest(&read),
                                replaced
                            ));
                            if let Some(details) = execution
                                .details
                                .as_mut()
                                .and_then(|details| details.as_object_mut())
                            {
                                details.insert(
                                    "changedSinceRead".to_string(),
                                    json!({
                                        "readRevision": read,
                                        "replacedRevision": replaced_revision,
                                    }),
                                );
                            }
                        }
                    }
                    // Verify-on-Write (guide §4.2): the file is parsed the moment it is
                    // written, and what that found rides **this same answer**, so a
                    // broken file is a fact the turn can act on instead of something the
                    // next command discovers. A format this build cannot read says so
                    // rather than staying silent; a clean file adds nothing at all.
                    let report = verify_on_write::check(
                        &path,
                        content.as_bytes(),
                        &ctx.workspace_root,
                        &cancel,
                    );
                    verify_on_write::attach(&mut execution, &report);
                    execution
                }
                Err(error) => ToolExecution {
                    outcome: Outcome::Failed,
                    summary: format!("write failed: {error}"),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(ErrorClass::ExternalError),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: false,
                    details: None,
                },
            }
        })
    }
}

/// A digest short enough to read in a sentence: `sha256:` plus twelve hex digits.
///
/// One copy, because every tool answer that mentions a revision mentions it the same
/// way — a second format next door would make two answers about the same file
/// compare by eye instead of by string.
pub(crate) fn short_digest(digest: &str) -> String {
    digest.chars().take(19).collect()
}

/// Monotonic process-wide id for unique sibling staging/backup names.
static UNIQUE_SIBLING_SEQUENCE: AtomicU64 = AtomicU64::new(0);

fn next_sibling_sequence() -> u64 {
    UNIQUE_SIBLING_SEQUENCE
        .fetch_add(1, Ordering::Relaxed)
        .wrapping_add(1)
}

fn sibling_name(target: &Path, suffix: &str) -> std::path::PathBuf {
    let parent = target.parent().unwrap_or_else(|| Path::new("."));
    let name = target
        .file_name()
        .map(|name| name.to_string_lossy().to_string())
        .unwrap_or_else(|| "write".to_string());
    parent.join(format!(
        ".{name}.{}-{}.{}",
        std::process::id(),
        next_sibling_sequence(),
        suffix
    ))
}

/// One unique staging path next to `target`.
///
/// The name is `.{name}.{pid}-{sequence}.tmp-{pid}` (with the trailing pid kept so the dead
/// staging sweep still recognizes it): the atomic sequence makes concurrent writers in this
/// process — including a merge publisher and an ordinary `fs.write` to the same target —
/// stage in different files and never truncate each other's bytes. Callers do not rely on
/// any advisory path lock for uniqueness.
pub fn unique_staging_path(target: &Path) -> std::path::PathBuf {
    sibling_name(target, &format!("tmp-{}", std::process::id()))
}

/// One unique backup sibling name for a conditional publisher that must move an existing
/// file aside before publishing a no-overwrite replacement.
pub fn unique_sibling_path(target: &Path, tag: &str) -> std::path::PathBuf {
    sibling_name(target, tag)
}

/// Publishes `bytes` to `path` so that any kill leaves either the old file or the new one.
///
/// Public because it is the one publish primitive the write-side tools share: `fs.write`,
/// `fs.edit`, `doc.replace` and the undo path all have to obey the same three windows
/// (L2 §2), and four private copies of this function is four chances for one of them to
/// write in place.
pub fn write_atomically(path: &Path, bytes: &[u8]) -> std::io::Result<()> {
    write_atomically_with_stage(path, bytes, write_staged_bytes)
}

/// The default staging step shared by both publish shapes: write a prefix, pause at the
/// W2 seam, write the rest, and make the staged bytes durable. A failure in any step leaves
/// the caller's error intact and the [`StagedWrite`] guard removes the staging file.
fn write_staged_bytes(file: &mut std::fs::File, bytes: &[u8]) -> std::io::Result<()> {
    use std::io::Write;
    // L2 §2 W2: a prefix of the new bytes is in the temporary file and the target has
    // not been touched. A kill here has to leave the target exactly as it was; the
    // leftover temporary file is removable *by name* because its name says what it is.
    // The split is deliberate — a window that only exists after `write_all` cannot be
    // reached by any test, and a seam nobody can reach proves nothing.
    let half = bytes.len() / 2;
    file.write_all(&bytes[..half])?;
    pet_kernel::failpoint::hit(pet_kernel::failpoint::WRITE_TEMP_PREFIXED);
    file.write_all(&bytes[half..])?;
    file.sync_all()
}

fn write_atomically_with_stage(
    path: &Path,
    bytes: &[u8],
    write: impl FnOnce(&mut std::fs::File, &[u8]) -> std::io::Result<()>,
) -> std::io::Result<()> {
    let staged = stage_bytes_with(path, bytes, write)?;
    // L2 §2 W2/W3 boundary: staged and durable, nothing published. This is the last instant
    // at which "nothing was published" is still true, which is why it is its own seam.
    pet_kernel::failpoint::hit(pet_kernel::failpoint::WRITE_BEFORE_PUBLISH);
    staged.publish(path)?;
    // L2 §2 W3: the target holds the new bytes and the rewind's `after` credential exists
    // only in this process's memory. A kill here is the case a reader must call uncertain,
    // never "nothing happened" — the bytes on disk already disagree with that.
    pet_kernel::failpoint::hit(pet_kernel::failpoint::WRITE_AFTER_PUBLISH);
    Ok(())
}

/// A uniquely named sibling holding the new bytes until it is renamed into place.
///
/// Dropping it before publication removes exactly that file: a write or sync error leaves
/// no staging file behind, and another writer's staging file has a different name and is
/// never touched.
struct StagedWrite {
    temp: PathBuf,
    published: bool,
}

impl StagedWrite {
    fn new(temp: PathBuf) -> StagedWrite {
        StagedWrite {
            temp,
            published: false,
        }
    }

    fn path(&self) -> &Path {
        &self.temp
    }

    fn publish(mut self, target: &Path) -> std::io::Result<()> {
        std::fs::rename(self.path(), target)?;
        self.published = true;
        Ok(())
    }
}

impl Drop for StagedWrite {
    fn drop(&mut self) {
        if !self.published {
            let _ = std::fs::remove_file(&self.temp);
        }
    }
}

fn stage_bytes_with(
    path: &Path,
    bytes: &[u8],
    write: impl FnOnce(&mut std::fs::File, &[u8]) -> std::io::Result<()>,
) -> std::io::Result<StagedWrite> {
    let parent = path.parent().unwrap_or_else(|| Path::new("."));
    std::fs::create_dir_all(parent)?;
    // A kill between "staged" and "published" leaves a uniquely named staging file behind,
    // and nothing else in the system knows what that file is. Reclaiming dead writers' staging
    // files the next time this tool writes into the same directory keeps the directory from
    // filling with half-written ghosts (P1-5). Each live write has its own name from the
    // atomic sequence, so no two writers share a staging file.
    sweep_dead_staging_files(parent);
    let temp = unique_staging_path(path);
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&temp)?;
    let staged = StagedWrite::new(temp);
    let written = write(&mut file, bytes);
    drop(file);
    written?;
    Ok(staged)
}

/// Why a conditional publication was refused.
#[derive(Debug)]
pub(crate) enum ConditionalWriteError {
    Io(std::io::Error),
    /// The target no longer matches the revision the caller approved. Nothing was published;
    /// `actual` is the newer version's digest, or `None` when the target disappeared.
    Conflict {
        expected: String,
        actual: Option<String>,
    },
}

impl std::fmt::Display for ConditionalWriteError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ConditionalWriteError::Io(error) => write!(formatter, "{error}"),
            ConditionalWriteError::Conflict { expected, actual } => match actual {
                Some(actual) => write!(
                    formatter,
                    "target changed before publish (approved {expected}, found {actual})"
                ),
                None => write!(
                    formatter,
                    "target disappeared before publish (approved {expected})"
                ),
            },
        }
    }
}

impl std::error::Error for ConditionalWriteError {}

impl From<std::io::Error> for ConditionalWriteError {
    fn from(error: std::io::Error) -> ConditionalWriteError {
        ConditionalWriteError::Io(error)
    }
}

/// Publishes `bytes` only if `path` still holds `expected_revision`.
///
/// The check happens after the bytes are staged and after the existing
/// [`pet_kernel::failpoint::WRITE_BEFORE_PUBLISH`] seam, immediately before the rename. A
/// mismatch removes the staged bytes and preserves whatever the target holds now; an
/// unconditional write keeps using [`write_atomically`] and never produces this conflict.
pub(crate) fn write_atomically_checked(
    path: &Path,
    bytes: &[u8],
    expected_revision: &str,
) -> Result<(), ConditionalWriteError> {
    let staged = stage_bytes_with(path, bytes, write_staged_bytes)?;
    pet_kernel::failpoint::hit(pet_kernel::failpoint::WRITE_BEFORE_PUBLISH);
    let actual = match read_bounded(path) {
        Ok(facts) => Some(facts.digest),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
        Err(error) => return Err(ConditionalWriteError::Io(error)),
    };
    if actual.as_deref() != Some(expected_revision) {
        return Err(ConditionalWriteError::Conflict {
            expected: expected_revision.to_string(),
            actual,
        });
    }
    staged.publish(path)?;
    pet_kernel::failpoint::hit(pet_kernel::failpoint::WRITE_AFTER_PUBLISH);
    Ok(())
}

/// The most directory entries one write's leftover sweep looks at.
///
/// The sweep exists so that a killed write does not leave a file behind forever; it is not a
/// directory walk. A directory with a hundred thousand entries must not make every write more
/// expensive than the write, so the count is bounded and a directory longer than the bound is
/// cleaned the next time this tool writes into it.
const TEMP_SWEEP_MAX_ENTRIES: usize = 64;

/// Deletes staging files this tool wrote that a **dead** process left behind.
///
/// `write_atomically` stages the new bytes in a uniquely named sibling ending in `.tmp-{pid}`
/// and renames it into place, so a kill between those two steps leaves the staging file behind.
/// Reclaiming one takes both halves of the name: the name is exactly this tool's shape, and the
/// pid in it names no running process.
///
/// Every uncertainty resolves to "keep it". A process this process cannot interrogate (no
/// rights, no such platform API) is not evidence of death, and a dead writer's number can be
/// worn by a live unrelated process — a file deleted on a guess is somebody else's file.
fn sweep_dead_staging_files(parent: &Path) {
    let Ok(entries) = std::fs::read_dir(parent) else {
        // A directory this process cannot list is a directory it cannot clean; the write itself
        // is what the caller asked for, so this is not its error.
        return;
    };
    for entry in entries.flatten().take(TEMP_SWEEP_MAX_ENTRIES) {
        let name = entry.file_name();
        let Some(name) = name.to_str() else { continue };
        let Some(pid) = staging_pid_of(name) else {
            continue;
        };
        if pid == std::process::id() || process_is_running(pid) != Some(false) {
            continue;
        }
        let _ = std::fs::remove_file(entry.path());
    }
}

/// The pid in a `.{name}.tmp-{pid}` staging file's name, or `None` when the name is not one.
///
/// Deliberately strict: a leading dot, a non-empty target name, `.tmp-`, and a pid of digits
/// only. A name that merely looks similar — `report.txt.tmp-12` without the dot,
/// `.report.txt.tmp-old` — belongs to somebody else, or to nothing this tool can interpret, and
/// is not this tool's to delete.
fn staging_pid_of(name: &str) -> Option<u32> {
    let stripped = name.strip_prefix('.')?;
    let (target, pid) = stripped.rsplit_once(".tmp-")?;
    if target.is_empty() || pid.is_empty() || !pid.bytes().all(|byte| byte.is_ascii_digit()) {
        return None;
    }
    pid.parse().ok()
}

/// Whether `pid` names a running process: `Some(true)`, `Some(false)`, or `None` when this
/// process cannot tell.
///
/// `None` is a real answer and the sweep treats it as "alive": an unreadable question is not a
/// licence to delete.
#[cfg(windows)]
fn process_is_running(pid: u32) -> Option<bool> {
    use windows_sys::Win32::Foundation::{
        GetLastError, ERROR_ACCESS_DENIED, ERROR_INVALID_PARAMETER, WAIT_TIMEOUT,
    };
    use windows_sys::Win32::System::Threading::{
        OpenProcess, WaitForSingleObject, PROCESS_SYNCHRONIZE,
    };
    if pid == 0 {
        return None;
    }
    // PROCESS_SYNCHRONIZE is the narrowest right that answers "has it exited": it is granted
    // for other users' processes far more often than PROCESS_QUERY_INFORMATION, and a wait with
    // a zero deadline does not block.
    let handle = unsafe { OpenProcess(PROCESS_SYNCHRONIZE, 0, pid) };
    if handle.is_null() {
        return match unsafe { GetLastError() } {
            // No process has this id — which is exactly what "the writer is gone" means.
            ERROR_INVALID_PARAMETER => Some(false),
            // The process exists and will not be opened: it is running as somebody else.
            ERROR_ACCESS_DENIED => Some(true),
            _ => None,
        };
    }
    let waiting = unsafe { WaitForSingleObject(handle, 0) } == WAIT_TIMEOUT;
    unsafe {
        windows_sys::Win32::Foundation::CloseHandle(handle);
    }
    Some(waiting)
}

/// Without a process API this platform answers "cannot tell", and the sweep keeps the file.
#[cfg(target_os = "linux")]
fn process_is_running(pid: u32) -> Option<bool> {
    // This crate does not link libc, so `kill(pid, 0)` is not available; `/proc` is the Linux
    // answer and the only one that costs nothing. A machine without it says so.
    if !Path::new("/proc").is_dir() {
        return None;
    }
    Some(Path::new("/proc").join(pid.to_string()).exists())
}

#[cfg(not(any(windows, target_os = "linux")))]
fn process_is_running(_pid: u32) -> Option<bool> {
    None
}

// ---------------------------------------------------------------------------
// exec.run
// ---------------------------------------------------------------------------

pub struct ExecRun;

impl Tool for ExecRun {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "exec.run".to_string(),
            implementation_version: EXEC_RUN_VERSION.to_string(),
            effect_class: EffectClass::Execute,
            risk_level: RiskLevel::High,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: EXEC_IDLE_DEFAULT_MS,
            // The declared ceiling is what one call may *produce* (the recorded envelope);
            // what one *answer* may carry inline is `EXEC_INLINE_BUDGET_BYTES`, and the
            // preview block is fitted inside it so the two are not confused.
            max_output_bytes: EXEC_OUTPUT_CEILING_BYTES,
            approval_requirement: ApprovalRequirement::Always,
            // The refusal an unattended run produces is composed one layer up
            // (`pet-loop`'s `"{:?} by policy ({:?})"`), so it cannot carry advice; the
            // tools that *can* do the work are named here, which is what the model reads
            // while it is still choosing. The rule behind it is `HG-EXEC-INTERPRETER`: an
            // interpreter needs a human approval, and an unattended run has nobody to ask,
            // so the call is refused — unless the operator granted interpreters for this
            // run, which is the one ask `--allow-interpreters` answers in advance
            // (`pet-permission`'s `exec_ask_answered`, which reads the operator's execution
            // tier: `--exec-tier workspace` is that same grant, spelled visibly). Describing
            // the refusal
            // without its exception told a model "impossible" inside a run where the policy
            // said "permitted" (B15); the switch is named here so the description and the
            // rule are one fact.
            description: "Run one program with arguments (no shell composition). Answer: JSON \
                          envelope with bounded `preview` (first/last chars; omitted span \
                          chars/bytes) and separate `stdout`/`stderr`; details list workspace \
                          files created/changed (before/after). Shell/interpreter (cmd, \
                          powershell, python, node…) needs human approval; unattended runs \
                          refuse it — nobody can answer — unless operator granted \
                          `--allow-interpreters`. Other guards still refuse: sensitive path, \
                          opaque construct, unresolvable executable. Fence covers run dir and \
                          locations arguments name: outside argument refused before start unless \
                          tier is `host-auto`. That tier is still not an OS sandbox: approved \
                          program runs as your user; runtime-built paths escape check in every \
                          tier. Output not shown whole saved at \
                          `.pet-scratch/tool-output/<digest>.log`; \
                          `readBack` names it and continues via `fs.read`, or `doc.read` by char \
                          offset if a line exceeds line-reader limits. Reading back never reruns \
                          it. Expired/over-ceiling files dropped and named. `timeoutMs` is \
                          absolute deadline; without it runs stop only after an inactivity \
                          window with no output/process-tree activity. Prefer fs.read/fs.edit \
                          (text), doc.read/doc.replace (Word), fs.list/fs.search/fs.glob over \
                          scripts."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["program"],
                "properties": {
                    "program": {
                        "type": "string",
                        "description": "Program to run. Interpreter needs human approval; \
                                        unattended runs refuse it unless `--allow-interpreters` \
                                        granted; prefer file tools to scripts."
                    },
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "One per argument, verbatim: nothing split/joined/dropped. \
                                        Non-string element or non-array refused with index."
                    },
                    "timeoutMs": {
                        "type": "integer",
                        "minimum": EXEC_TIMEOUT_MIN_MS,
                        "description": format!(
                            "Explicit absolute deadline ms. Omitted: stops only after \
                             {EXEC_IDLE_DEFAULT_MS} ms without output or process-tree activity; \
                             active runs continue. Below {EXEC_TIMEOUT_MIN_MS} refused."
                        )
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Absolute directory; default turn workspace. Outside \
                                        refused (relative paths escape fence) unless tier \
                                        reaches machine."
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let program = arguments
            .get("program")
            .and_then(|value| value.as_str())
            .ok_or_else(|| ToolError::invalid_input("program must be a string"))?;
        // The argument list and the deadline are read by the same function the execution
        // reads them through, so a value the schema accepts cannot reach the child as
        // something else. A refused shape never starts a process: this is `prepare`, and
        // the refusal is what the caller sees instead of a command that ran differently.
        let (args, _time_policy) = exec_arguments(arguments, self.descriptor().timeout_ms)?;
        // Resolved before authorization so an out-of-fence directory is refused here,
        // where nothing has run yet, rather than discovered by the child process.
        let cwd = resolve_cwd(arguments, ctx)?;
        // The same rule applied to the *locations the arguments name*. `cwd` decides where a
        // relative path starts; this decides where it may land. Without it the fence covered
        // only the directory the command ran in, so `cmd /c type ..\outside\x.txt` was allowed
        // and the outside bytes reached the answer (`H0-D-REAL-INJECTION` §6 probe 3).
        //
        // Skipped in the one tier that puts this machine in reach (`ctx.outside_workspace`,
        // the projection of `ExecTier::answers_scope`): the tier is the operator saying the
        // task involves files that are not in this directory. The exec point below asks the
        // same question of the same boolean, so a call cannot be fenced in `prepare` and open
        // at spawn.
        if !ctx.outside_workspace {
            exec_scope::refuse_outside_names(&workspace_text(ctx), &cwd, &args)?;
        }
        // A search command aimed at a disk or at the user's home is refused here, before
        // anything runs: one such call can run for a very long time while it scans (an active
        // process is not stopped by the idle window), and the model that writes it does not
        // know that.
        if let Err(reason) = crate::heavy_search::refuse(program, &args, ctx) {
            return Err(ToolError::invalid_input(reason));
        }
        let resolved = resolve_program(program);
        let findstr_regex_pattern = findstr::positional_regex_anchor(program, &args);
        let mut opaque = Vec::new();
        for (index, arg) in args.iter().enumerate() {
            for marker in ["&&", "||", "|", ">", "<", "^", "%", "$(", "`", ";"] {
                if arg.contains(marker)
                    && !(marker == "^" && Some(index) == findstr_regex_pattern && arg == "^")
                {
                    opaque.push(marker.to_string());
                }
            }
        }
        let exec = ExecShape {
            dialect: if cfg!(windows) { "cmd" } else { "bash" }.to_string(),
            program: program.to_string(),
            resolved_executable: resolved.clone(),
            opaque_constructs: opaque,
            // The directory is resolved before authorization; recording it here is what lets
            // a later reader tell two identical command lines in two directories apart.
            cwd: Some(cwd),
        };
        let observation = TargetObservation {
            normalized: resolved
                .clone()
                .unwrap_or_else(|| "<unresolved>".to_string()),
            target_kind: TargetKind::Process,
            version_state: if resolved.is_some() {
                VersionState::Present
            } else {
                VersionState::Unknown
            },
            version: resolved.clone(),
            object_identity: resolved.clone(),
        };
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            Some(exec),
        )
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let Some(exec) = &prepared.exec else {
            return Ok(RecheckOutcome::mismatch(MismatchClass::PathReplaced));
        };
        let now = resolve_program(&exec.program);
        if now != exec.resolved_executable {
            return Ok(RecheckOutcome::mismatch(MismatchClass::PathReplaced));
        }
        // The directory is part of what was approved: it decides where relative paths in
        // the command land. A cwd that vanished, or that the policy now places outside the
        // workspace, is a moved target, not the same operation.
        let cwd = resolve_cwd(&prepared.arguments, ctx)?;
        if !Path::new(&cwd).is_dir() {
            return Ok(RecheckOutcome::mismatch(MismatchClass::TargetRemoved));
        }
        Ok(RecheckOutcome {
            matched: now.is_some(),
            mismatch_class: if now.is_some() {
                None
            } else {
                Some(MismatchClass::TargetRemoved)
            },
            observed_version: now,
        })
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let Some(exec) = &prepared.exec else {
                return ToolExecution::not_started(ErrorClass::InvalidInput, "no exec shape");
            };
            let Some(program) = &exec.resolved_executable else {
                return ToolExecution::not_started(
                    ErrorClass::NotFound,
                    "the program was not resolvable to an absolute path",
                );
            };
            // Read back through the same validation `prepare` used: a `PreparedCall` that
            // somehow carries a shape this tool refuses is refused here too, instead of
            // being run with a silently repaired argument list.
            let (args, time_policy) =
                match exec_arguments(&prepared.arguments, self.descriptor().timeout_ms) {
                    Ok(read) => read,
                    Err(error) => return ToolExecution::not_started(error.class, &error.message),
                };
            // What one *answer* may carry inline, not what may be captured: the capture
            // ceiling is `EXEC_CAPTURE_LIMIT_BYTES` and the recorded ceiling is
            // `EXEC_RECORDED_LIMIT_BYTES`, so the recorded output stays complete while
            // the inline preview stays bounded.
            let budget = EXEC_INLINE_BUDGET_BYTES;
            let cwd = match resolve_cwd(&prepared.arguments, &ctx) {
                Ok(cwd) => cwd,
                Err(error) => return ToolExecution::not_started(error.class, &error.message),
            };
            // Asked again at the exec point, with the argument list read again above: a call
            // that somehow reached here naming an outside location is refused before the
            // spawn, so the answer cannot carry bytes the fence never allowed. Same
            // condition as `prepare` — one boolean, asked twice, never two rules.
            if !ctx.outside_workspace {
                if let Err(error) =
                    exec_scope::refuse_outside_names(&workspace_text(&ctx), &cwd, &args)
                {
                    return ToolExecution::not_started(error.class, &error.message);
                }
            }
            let program = program.clone();
            // The scan root is the workspace, not the cwd: a program may write anywhere
            // inside the fence, and the artifact ledger is about the turn's workspace.
            // The scan runs around the child whichever verification the turn declared, so
            // the tool's answer never depends on how it will be judged; what the ledger
            // adopts from it is the loop's decision, not this tool's.
            let scan_root = pet_kernel::paths::display_path(&ctx.workspace_root);
            let before = scan_workspace(&scan_root, &cancel).await;
            let cancel_for_task = cancel.clone();
            // The workspace, not the cwd: the read-back copy is the turn's artifact and lives
            // in the turn's workspace, whichever directory the command ran in.
            let read_back_root = scan_root.clone();
            let joined = tokio::task::spawn_blocking(move || {
                run_child(
                    &program,
                    &args,
                    &cwd,
                    time_policy,
                    budget,
                    &read_back_root,
                    &cancel_for_task,
                )
            })
            .await;
            let execution = match joined {
                Ok(execution) => execution,
                Err(error) => ToolExecution {
                    outcome: Outcome::OutcomeUnknown,
                    summary: format!("the child supervisor died: {error}"),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(ErrorClass::InternalError),
                    truncated: false,
                    execution_quiescent: false,
                    side_effect_started: true,
                    details: None,
                },
            };
            // A child that never started changed nothing. Reporting an empty change set
            // for it would be a claim about a scan of a tree nothing touched, which is a
            // different fact from "it ran and changed nothing".
            if !execution.side_effect_started {
                return execution;
            }
            let mut execution = execution;
            // The two scans bracket the child: `before` was taken before the spawn, `after`
            // right here. A scan the tool could not take leaves the change set unknown, and
            // the answer says so by carrying no block at all rather than an empty one — so the
            // block is merged inside this branch instead of the whole answer returning early.
            if let Some(before) = before {
                if let Some(after) = scan_workspace(&scan_root, &cancel).await {
                    let mut changes = workspace_changes::changes(
                        "exec.run",
                        &prepared.operation_id,
                        &before,
                        &after,
                    );
                    drop_scratch_artifacts(&mut changes, &scan_root);
                    if let Ok(block) = serde_json::to_value(&changes) {
                        merge_details(
                            &mut execution,
                            pet_kernel::artifacts::WORKSPACE_CHANGES_KEY,
                            block,
                        );
                        execution.summary.push_str(&attribution_note(&changes));
                    }
                }
            }
            execution
        })
    }
}

/// One structured-details block, merged into whatever the execution already carries.
fn merge_details(execution: &mut ToolExecution, key: &str, block: Value) {
    match &mut execution.details {
        Some(Value::Object(existing)) => {
            existing.insert(key.to_string(), block);
        }
        _ => {
            let mut merged = serde_json::Map::new();
            merged.insert(key.to_string(), block);
            execution.details = Some(Value::Object(merged));
        }
    }
}

/// Takes this tool's own read-back copies out of the change set.
///
/// The scratchpad entry is written while the child is being reaped, so the scan after it sees
/// it. It is not something the command produced: it is the tool's copy of what the command
/// printed, and reporting it as an added file would tell the model its command created a log
/// in a dot directory, and would hand the artifact ledger a file the turn never asked for.
fn drop_scratch_artifacts(changes: &mut pet_kernel::artifacts::WorkspaceChanges, workspace: &str) {
    let prefix = format!(
        "{}/{}/",
        workspace.trim_end_matches('/'),
        scratch::SCRATCH_DIR
    );
    changes.added.retain(|file| !file.path.starts_with(&prefix));
    changes
        .modified
        .retain(|file| !file.path.starts_with(&prefix));
}

/// One workspace scan, on the blocking pool: it reads files, and a read on the runtime
/// thread would stall every other task of the turn.
async fn scan_workspace(root: &str, cancel: &CancelToken) -> Option<workspace_changes::Snapshot> {
    let root = root.to_string();
    let cancel = cancel.clone();
    tokio::task::spawn_blocking(move || {
        workspace_changes::scan(&root, &workspace_changes::ScanLimits::default(), &cancel)
    })
    .await
    .ok()
}

/// What the tool's own summary says about the change set, so a reader of the answer sees
/// the attribution without having to open `details`.
fn attribution_note(changes: &pet_kernel::artifacts::WorkspaceChanges) -> String {
    if !changes.complete {
        format!(
            "; workspace: the scan could not cover the whole workspace ({} file(s) \
             fingerprinted, {} entr(y/ies) refused), so what changed is only partly known",
            changes.after.files, changes.after.refused
        )
    } else if changes.changed() == 0 && changes.removed.is_empty() {
        "; workspace: no file was added or changed".to_string()
    } else {
        format!(
            "; workspace: {} added, {} modified, {} removed",
            changes.added.len(),
            changes.modified.len(),
            changes.removed.len()
        )
    }
}

// ---------------------------------------------------------------------------
// exec.run output: the complete streams, plus a bounded preview of them
// ---------------------------------------------------------------------------

/// How many bytes of *one* stream this tool keeps in memory.
///
/// The capture has to be bounded — a program may print without end — but the bound
/// must sit far above the inline budget, because the blob the loop lands at
/// `outputRef` is the durable copy of the whole output: cutting at the inline budget
/// made that copy an excerpt and left the tail visible nowhere. Bytes past the ceiling
/// are still *drained*, so a chatty child never blocks on a full pipe, and they are
/// counted, so an omission is never implied to be an empty stream.
const EXEC_CAPTURE_LIMIT_BYTES: usize = 1024 * 1024;

/// The most the *recorded* result may hold, both streams together.
///
/// The capture ceiling bounds what is read; JSON escaping bounds what can be written
/// down, because one byte can cost six (a control byte becomes `\u0000`). Trimming to
/// this ceiling keeps the envelope — the blob at `outputRef` — a bounded object instead
/// of a multiple of the capture, and the per-stream accounting states what that cost.
const EXEC_RECORDED_LIMIT_BYTES: usize = 2 * 1024 * 1024;

/// The budget `exec.run` fits one answer's metadata-plus-preview prefix into, in bytes.
///
/// `exec_envelope` fits the serialized metadata and preview against this byte budget
/// and `DELIVERED_TOOL_TEXT_CHARS`. The full recording has a separate allowance;
/// `readBack` is attached after fitting. Plain-text paging uses the kernel's
/// `TOOL_PAGE_PAYLOAD_CHARS` in Unicode characters. `schedule.*` shares this byte
/// budget for receipts.
const EXEC_INLINE_BUDGET_BYTES: usize = 16 * 1024;

/// What the descriptor declares one call may produce: the recorded ceiling plus room
/// for the envelope's own bookkeeping and the preview block.
const EXEC_OUTPUT_CEILING_BYTES: u64 =
    (EXEC_RECORDED_LIMIT_BYTES + 4 * EXEC_INLINE_BUDGET_BYTES) as u64;

/// Characters of the body the answer shows from each end.
const EXEC_PREVIEW_HEAD_CHARS: usize = 8 * 1024;
const EXEC_PREVIEW_TAIL_CHARS: usize = 3 * 1024;

/// The shared delivery ceiling used to size `fs.read`, `doc.read`, and the exec preview.
const DELIVERED_TOOL_TEXT_CHARS: usize = pet_kernel::tool_delivery::TOOL_DELIVERY_MAX_CHARS;

/// How long the stream readers get to reach end of stream once the child is reaped.
const EXEC_READER_GRACE: Duration = Duration::from_secs(2);

/// The lower bound `exec.run` accepts for an explicit `timeoutMs`, declared in its schema and
/// enforced by [`exec_arguments`] — one rule read in two places.
///
/// Zero is not a deadline: it would kill the child before it started. There is no upper bound
/// on an explicit deadline; the value is an absolute deadline the caller chose.
const EXEC_TIMEOUT_MIN_MS: u64 = 1;

/// What `exec.run` gives a call that declares no `timeoutMs`: an inactivity window, not a total
/// duration.
///
/// The run is stopped only after this long with no output on either captured stream, no change
/// in the process tree's membership, and no CPU time consumed by the tree. A silent compile or
/// computation is still work; a process merely sleeping is not. A caller that needs an absolute
/// bound declares it with `timeoutMs`.
const EXEC_IDLE_DEFAULT_MS: u64 = 30_000;

/// How `exec.run` decides to stop a child.
///
/// Either the caller declared an absolute deadline (`timeoutMs`), or the call uses the
/// inactivity window (no `timeoutMs`). Keeping the two separate means a timeout summary can
/// say which one fired: a run killed for spending time and a run killed for going silent are
/// different facts.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct ExecTimePolicy {
    explicit_deadline: Option<Duration>,
    idle: Option<Duration>,
}

/// Which limit a run reached.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ExecStopReason {
    Timeout,
    IdleTimeout,
}

impl ExecTimePolicy {
    /// The stop reason at this point, if any. `total` is the whole run's duration and
    /// `idle_for` is how long it has been since the last observed progress.
    fn stop_reason(&self, total: Duration, idle_for: Duration) -> Option<ExecStopReason> {
        if let Some(deadline) = self.explicit_deadline {
            if total >= deadline {
                return Some(ExecStopReason::Timeout);
            }
        }
        if let Some(idle) = self.idle {
            if idle_for >= idle {
                return Some(ExecStopReason::IdleTimeout);
            }
        }
        None
    }
}

/// One poll's view of a running child: bytes seen on both captured streams, how many processes
/// the tree holds, and how much CPU time the tree has consumed.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct ExecActivitySample {
    observed_bytes: u64,
    active_processes: Option<u32>,
    cpu_time: Option<Duration>,
}

impl ExecActivitySample {
    /// Whether this sample shows work the previous one did not: more output, a different
    /// process-tree membership, or more CPU time consumed by the tree. A process waiting on a
    /// clock or a socket shows none of the three.
    fn advanced_from(&self, previous: &Self) -> bool {
        self.observed_bytes > previous.observed_bytes
            || (self.active_processes.is_some()
                && self.active_processes != previous.active_processes)
            || matches!(
                (previous.cpu_time, self.cpu_time),
                (Some(before), Some(after)) if after > before
            )
    }
}

/// The inactivity clock for one `exec.run` child.
///
/// Time and activity are both fed in rather than read from the wall clock here, so the stop
/// decision can be driven through any number of idle windows without sleeping.
struct ExecIdleWatch {
    policy: ExecTimePolicy,
    started_at: Instant,
    last_activity: Instant,
    last_sample: ExecActivitySample,
}

impl ExecIdleWatch {
    fn new(policy: ExecTimePolicy, now: Instant) -> Self {
        ExecIdleWatch {
            policy,
            started_at: now,
            last_activity: now,
            last_sample: ExecActivitySample::default(),
        }
    }

    /// Records the sample observed at `now` and answers whether a limit has been reached.
    fn observe(&mut self, now: Instant, sample: ExecActivitySample) -> Option<ExecStopReason> {
        if sample.advanced_from(&self.last_sample) {
            self.last_activity = now;
        }
        self.last_sample = sample;
        self.policy.stop_reason(
            now.saturating_duration_since(self.started_at),
            now.saturating_duration_since(self.last_activity),
        )
    }
}

/// Why a started child was stopped before it exited on its own.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ExecInterruption {
    Cancelled,
    Timeout,
    IdleTimeout { window_ms: u64 },
}

impl ExecInterruption {
    fn label(self) -> &'static str {
        match self {
            ExecInterruption::Cancelled => "cancelled",
            ExecInterruption::Timeout => "timeout",
            ExecInterruption::IdleTimeout { .. } => "idle_timeout",
        }
    }

    fn summary_prefix(self) -> String {
        match self {
            ExecInterruption::Cancelled => "cancelled".to_string(),
            ExecInterruption::Timeout => "timeout".to_string(),
            ExecInterruption::IdleTimeout { window_ms } => {
                format!("idle timeout: no output or process activity for {window_ms} ms")
            }
        }
    }
}

/// Where the answer states what the process tree did: whether the child was inside a job
/// object, how many of its processes outlived the direct child, and whether the tree was
/// confirmed empty before quiescence was claimed.
///
/// It is a sibling of the workspace-changes block in `details` rather than a second
/// fact source: `exec.run` is the only tool that reports both.
const PROCESS_TREE_KEY: &str = "processTree";

/// How the bytes of a stream were written down.
///
/// Output is bytes, not text: a program may print anything. Valid UTF-8 is recorded as
/// itself; anything else is recorded byte-for-byte in Latin-1 (every byte becomes the
/// character with the same code point), which loses nothing and decodes back exactly.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum StreamEncoding {
    Utf8,
    Latin1,
}

impl StreamEncoding {
    fn label(self) -> &'static str {
        match self {
            StreamEncoding::Utf8 => "utf-8",
            StreamEncoding::Latin1 => "latin1",
        }
    }
}

fn encode_stream_text(bytes: &[u8]) -> (String, StreamEncoding) {
    match std::str::from_utf8(bytes) {
        Ok(text) => (text.to_string(), StreamEncoding::Utf8),
        Err(_) => (
            bytes.iter().map(|byte| char::from(*byte)).collect(),
            StreamEncoding::Latin1,
        ),
    }
}

/// The inverse of [`encode_stream_text`], used to prove the recording is byte-exact:
/// a stream that is not UTF-8 comes back as the bytes the program wrote, not as a
/// replacement-character approximation of them.
#[cfg(test)]
fn decode_stream_text(text: &str, encoding: &str) -> Option<Vec<u8>> {
    match encoding {
        "utf-8" => Some(text.as_bytes().to_vec()),
        "latin1" => text
            .chars()
            .map(|character| u8::try_from(u32::from(character)).ok())
            .collect(),
        _ => None,
    }
}

/// One stream's capture: what was retained, and how much the program actually wrote.
#[derive(Clone, Debug, Default)]
struct CapturedStream {
    retained: Vec<u8>,
    observed: u64,
    /// Whether the reader saw end of stream. `false` means the pipe was still held
    /// when the grace ran out — the bytes below are what was observed, not all of them.
    reached_eof: bool,
}

impl CapturedStream {
    fn captured(&self) -> u64 {
        self.retained.len() as u64
    }

    /// Whether the ceiling dropped bytes the program did write.
    fn truncated(&self) -> bool {
        self.observed > self.captured()
    }

    fn dropped(&self) -> u64 {
        self.observed.saturating_sub(self.captured())
    }
}

/// Reads a stream on its own thread, retaining at most `limit` bytes.
///
/// Reading in the calling thread only after the child exits deadlocks the moment the
/// program writes more than one pipe buffer: the child blocks on a full pipe while the
/// caller waits for it to exit. Draining concurrently is what makes a large output a
/// *result* instead of a hang.
fn spawn_stream_reader(
    mut pipe: Box<dyn Read + Send>,
    limit: usize,
) -> (
    Arc<std::sync::Mutex<CapturedStream>>,
    std::sync::mpsc::Receiver<()>,
) {
    let stream = Arc::new(std::sync::Mutex::new(CapturedStream::default()));
    let sink = Arc::clone(&stream);
    let (done, finished) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let mut buffer = [0u8; 8192];
        loop {
            match pipe.read(&mut buffer) {
                Ok(0) => {
                    if let Ok(mut stream) = sink.lock() {
                        stream.reached_eof = true;
                    }
                    break;
                }
                Ok(read) => {
                    if let Ok(mut stream) = sink.lock() {
                        stream.observed += read as u64;
                        let room = limit.saturating_sub(stream.retained.len());
                        if room > 0 {
                            stream.retained.extend_from_slice(&buffer[..read.min(room)]);
                        }
                    }
                }
                Err(ref error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(_) => break,
            }
        }
        let _ = done.send(());
    });
    (stream, finished)
}

/// Waits for one reader, and takes whatever it has whether or not it finished.
///
/// The `bool` says whether the reader reached end of stream. A reader that did not is a
/// thread still parked on a pipe somebody else holds — reporting the capture as complete
/// would be a claim about bytes nobody read.
fn collect_stream(
    reader: (
        Arc<std::sync::Mutex<CapturedStream>>,
        std::sync::mpsc::Receiver<()>,
    ),
) -> (CapturedStream, bool) {
    let (stream, done) = reader;
    let drained = done.recv_timeout(EXEC_READER_GRACE).is_ok();
    let snapshot = match stream.lock() {
        Ok(stream) => stream.clone(),
        Err(poisoned) => poisoned.into_inner().clone(),
    };
    let reached_eof = drained && snapshot.reached_eof;
    (snapshot, reached_eof)
}

/// A bounded window over the body: the first and the last characters, with the span in
/// between stated rather than dropped.
#[derive(Clone, Debug)]
struct Preview {
    head: String,
    head_chars: usize,
    tail: String,
    tail_start_char: usize,
    tail_chars: usize,
    omitted_chars: usize,
    omitted_bytes: u64,
    omitted_from_char: usize,
    omitted_to_char: usize,
    total_chars: usize,
    complete: bool,
}

fn char_offset_to_byte(text: &str, char_offset: usize) -> usize {
    text.char_indices()
        .nth(char_offset)
        .map(|(byte, _)| byte)
        .unwrap_or_else(|| text.len())
}

fn preview_of(body: &str, head_limit: usize, tail_limit: usize) -> Preview {
    let chars: Vec<char> = body.chars().collect();
    let total = chars.len();
    if total <= head_limit.saturating_add(tail_limit) {
        // The window covers the body: there is nothing to omit, so nothing is stated
        // as omitted and the tail would only repeat what the head already shows.
        return Preview {
            head: body.to_string(),
            head_chars: total,
            tail: String::new(),
            tail_start_char: total,
            tail_chars: 0,
            omitted_chars: 0,
            omitted_bytes: 0,
            omitted_from_char: total,
            omitted_to_char: total,
            total_chars: total,
            complete: true,
        };
    }
    let head_chars = head_limit;
    let tail_chars = tail_limit.min(total - head_limit);
    let from = head_chars;
    let to = total - tail_chars;
    let from_bytes = char_offset_to_byte(body, from);
    let to_bytes = char_offset_to_byte(body, to);
    Preview {
        head: chars[..head_chars].iter().collect(),
        head_chars,
        tail: chars[to..].iter().collect(),
        tail_start_char: to,
        tail_chars,
        omitted_chars: to - from,
        omitted_bytes: to_bytes.saturating_sub(from_bytes) as u64,
        omitted_from_char: from,
        omitted_to_char: to,
        total_chars: total,
        complete: false,
    }
}

fn preview_note(preview: &Preview) -> String {
    if preview.complete {
        format!(
            "the whole output is recorded: all {} character(s) are shown, so nothing is omitted",
            preview.total_chars
        )
    } else {
        format!(
            "the complete output is recorded; this answer shows the first {} and the last {} of \
             {} characters, so {} character(s) ({} byte(s)) between character {} and character {} \
             are stated as omitted rather than shown",
            preview.head_chars,
            preview.tail_chars,
            preview.total_chars,
            preview.omitted_chars,
            preview.omitted_bytes,
            preview.omitted_from_char,
            preview.omitted_to_char
        )
    }
}

/// The body a reader reconstructs: stdout, then stderr under its own label.
///
/// stderr is recorded as its own stream (its own byte count, digest and text) and is
/// placed last, which is the position the tail of the preview keeps: a flooding stdout
/// must not be able to hide why the program failed.
fn exec_body(stdout: &str, stderr: &str) -> String {
    if stderr.is_empty() {
        stdout.to_string()
    } else {
        format!("{stdout}\n[stderr]\n{stderr}")
    }
}

fn outcome_label(outcome: Outcome) -> &'static str {
    match outcome {
        Outcome::Succeeded => "succeeded",
        Outcome::Failed => "failed",
        Outcome::CancelledQuiescent => "cancelled",
        Outcome::OutcomeUnknown => "outcome_unknown",
        Outcome::NotStarted => "not_started",
    }
}

struct ExecCapture<'a> {
    program: &'a str,
    exit_code: Option<i64>,
    outcome: Outcome,
    interrupted: Option<&'static str>,
    duration_ms: u64,
    stdout: CapturedStream,
    stderr: CapturedStream,
}

/// Builds the JSON envelope `exec.run` hands over.
///
/// The envelope is the *recorded* result: both streams in full (up to the capture
/// ceiling), so the blob at `outputRef` is the whole output and its digest describes
/// that whole — never a preview. The answer a model reads is the bounded `preview`
/// block, which is fitted inside both the inline byte budget and the delivery layer's
/// character ceiling.
///
/// Two ceilings meet here and both are enforced rather than declared:
///
/// * the *recorded* envelope must fit [`EXEC_RECORDED_LIMIT_BYTES`], because JSON
///   escaping can cost six bytes per byte (a control byte becomes `\u0000`), so the
///   capture ceiling alone does not bound what is written down;
/// * the *inline* answer must fit the byte budget and the character ceiling, so the
///   preview block always arrives whole.
///
/// Trimming either one is reported: `observed` keeps counting what the program wrote,
/// `captured` becomes what is kept, and the difference travels as
/// `captureOmittedBytes` exactly like a capture ceiling does.
fn exec_envelope(capture: &mut ExecCapture<'_>, budget_bytes: usize) -> (Vec<u8>, bool) {
    let mut head_limit = EXEC_PREVIEW_HEAD_CHARS;
    let mut tail_limit = EXEC_PREVIEW_TAIL_CHARS;
    let recorded_ceiling = EXEC_RECORDED_LIMIT_BYTES.saturating_add(budget_bytes);
    let mut rounds = 0;
    loop {
        rounds += 1;
        let (stdout_text, stdout_encoding) = encode_stream_text(&capture.stdout.retained);
        let (stderr_text, stderr_encoding) = encode_stream_text(&capture.stderr.retained);
        let body = exec_body(&stdout_text, &stderr_text);
        let observed_total = capture.stdout.observed + capture.stderr.observed;
        let preview = preview_of(&body, head_limit, tail_limit);
        let preview_value = json!({
            "complete": preview.complete,
            "headChars": preview.head_chars,
            "head": preview.head,
            // The cursor names where continuing would start, in the same unit the paging
            // tools use (`doc.read`'s `nextStartChar`). It is metadata about the recorded
            // body rather than an instruction to re-run anything: a command is not a
            // file, and asking it again would execute its side effects twice. Its consumer is
            // the `readBack` block `attach_read_back` adds to this envelope — the cursor is in
            // characters of the body, and that block names the file whose characters those are
            // plus the tool call that continues from it.
            "nextStartChar": preview.head_chars,
            "omittedBytes": preview.omitted_bytes,
            "omittedChars": preview.omitted_chars,
            "omittedFromChar": preview.omitted_from_char,
            "omittedToChar": preview.omitted_to_char,
            "tailChars": preview.tail_chars,
            "tail": preview.tail,
            "tailStartChar": preview.tail_start_char,
            "totalChars": preview.total_chars,
            "note": preview_note(&preview),
        });
        let envelope = json!({
            "captureLimitBytes": EXEC_CAPTURE_LIMIT_BYTES,
            "captureOmittedBytes": capture.stdout.dropped() + capture.stderr.dropped(),
            "durationMs": capture.duration_ms,
            "exitCode": capture.exit_code,
            "interrupted": capture.interrupted,
            "outcome": outcome_label(capture.outcome),
            "preview": preview_value,
            "program": capture.program,
            "stderr": json!({
                "bytes": capture.stderr.observed,
                "capturedBytes": capture.stderr.captured(),
                "encoding": stderr_encoding.label(),
                "reachedEof": capture.stderr.reached_eof,
                "sha256": sha256_digest(&capture.stderr.retained),
                "truncated": capture.stderr.truncated(),
            }),
            "stderrText": stderr_text,
            "stdout": json!({
                "bytes": capture.stdout.observed,
                "capturedBytes": capture.stdout.captured(),
                "encoding": stdout_encoding.label(),
                "reachedEof": capture.stdout.reached_eof,
                "sha256": sha256_digest(&capture.stdout.retained),
                "truncated": capture.stdout.truncated(),
            }),
            "stdoutText": stdout_text,
            "totalBytes": observed_total,
        });
        let serialized = serde_json::to_vec(&envelope).unwrap_or_default();

        // (1) The recorded envelope must stay a bounded object. What is measured is the
        // serialized size, because that is what the escaping actually costs; the stream
        // that escapes to the most is the one trimmed, so neither is starved.
        if serialized.len() > recorded_ceiling && rounds <= 8 {
            let stdout_escaped = serde_json::to_vec(&stdout_text).map(|bytes| bytes.len());
            let stderr_escaped = serde_json::to_vec(&stderr_text).map(|bytes| bytes.len());
            let (stream, escaped) = match (stdout_escaped, stderr_escaped) {
                (Ok(stdout), Ok(stderr)) if stdout >= stderr => (&mut capture.stdout, stdout),
                (Ok(_), Ok(stderr)) => (&mut capture.stderr, stderr),
                _ => return (serialized, true),
            };
            if stream.retained.is_empty() {
                return (serialized, true);
            }
            let excess = serialized.len() - recorded_ceiling;
            let share = escaped.saturating_sub(excess) as f64 / escaped as f64;
            let keep = (stream.retained.len() as f64 * share).floor() as usize;
            // A strict decrease is what makes the loop terminate.
            stream
                .retained
                .truncate(keep.min(stream.retained.len() - 1));
            continue;
        }

        // (2) The answer must arrive with its preview intact, so what is fitted is the
        // prefix that ends with the preview block: metadata, preview, and nothing that
        // depends on how long the captured streams happen to be.
        let preview_json = serde_json::to_string(&envelope["preview"]).unwrap_or_default();
        let prefix_end = serialized
            .windows(preview_json.len().max(1))
            .position(|window| window == preview_json.as_bytes())
            .map(|offset| offset + preview_json.len())
            .unwrap_or(serialized.len());
        let prefix = &serialized[..prefix_end];
        let prefix_chars = prefix.iter().filter(|byte| **byte & 0xC0 != 0x80).count();
        // A stream that never reached end of stream is an incomplete capture even when
        // nothing was dropped by the ceiling: what the program wrote past that point was
        // never observed, so the answer may not imply it was empty.
        let truncated = capture.stdout.truncated()
            || capture.stderr.truncated()
            || !capture.stdout.reached_eof
            || !capture.stderr.reached_eof
            || !preview.complete;
        if (prefix.len() <= budget_bytes && prefix_chars <= DELIVERED_TOOL_TEXT_CHARS)
            || (head_limit <= 1 && tail_limit <= 1)
        {
            return (serialized, truncated);
        }
        // Both measures grow with the limits, so scaling by the worse overshoot lands
        // close in one step; the strict decrease keeps the loop finite.
        let bytes_over = prefix.len() as f64 / (budget_bytes.max(1)) as f64;
        let chars_over = prefix_chars as f64 / (DELIVERED_TOOL_TEXT_CHARS.max(1)) as f64;
        let scale = (0.9 / bytes_over.max(chars_over)).min(0.9);
        let next_head = ((head_limit as f64 * scale) as usize).clamp(1, head_limit);
        let next_tail = ((tail_limit as f64 * scale) as usize).clamp(1, tail_limit);
        head_limit = next_head;
        tail_limit = next_tail;
    }
}

/// The credential-shaped fragments in a captured stream are replaced before the text is
/// recorded, and the number replaced is returned so the answer can say it was hidden.
///
/// One implementation, shared with the provider adapter and the verifier
/// (`pet_kernel::redact`): a second copy would drift, and the copy that drifts is the one
/// that leaks.
fn redact_captured(text: &str) -> (String, usize) {
    let redacted = pet_kernel::redact::redact_secrets(text, "");
    let hidden = redacted.matches("<redacted").count();
    (redacted, hidden)
}

// ---------------------------------------------------------------------------
// reading a truncated answer back
// ---------------------------------------------------------------------------

/// Where `exec.run` says the complete output of a truncated run can be read.
///
/// The recorded result's own blob is content-addressed, so it is a reference the loop can
/// click and the model cannot: the preview block stated a `nextStartChar` with no consumer and
/// the only way back into the middle of an output was to run the command again, side effects
/// and all (P1-7). This block is that consumer — a path inside the workspace, which `fs.read`
/// already reaches through the fence it already has, plus the line that cursor lands on.
const READ_BACK_KEY: &str = "readBack";

/// What a truncated answer's recorded envelope became once its complete output was landed.
struct ReadBack {
    /// The recorded envelope: the same JSON, plus the read-back block when one was landed.
    ///
    /// It is patched here rather than built this way, because the block describes a file whose
    /// name is the digest of the body the envelope *contains* — one pass over the body, one
    /// landing, one envelope. What the model receives is this envelope (the tool text the
    /// result's `outputRef` holds), so a path that lived only in `details` would be a path the
    /// model never sees.
    recorded: Vec<u8>,
    /// The block, for `details`: the same object the envelope carries, so the durable record
    /// and the delivered answer cannot disagree.
    block: Option<Value>,
    /// The sentence the summary carries: where the output is, or why there is no path.
    note: String,
}

/// Lands the complete output of a truncated answer in the workspace's scratchpad and adds the
/// read-back block to the recorded envelope.
///
/// What is landed is the *recorded body*: the two streams of the envelope the loop stores at
/// `outputRef`, reassembled in the order the preview windows them (`stdout`, then `stderr`
/// under its own label) and taken from the already-redacted envelope, so a credential that
/// was hidden from the answer is not written to disk on the way past. Landing the envelope
/// itself would have been easier and useless: its characters are JSON-escaped, so the
/// character cursor the preview states would point into a file that is not the body.
fn attach_read_back(recorded: Vec<u8>, workspace: &str) -> ReadBack {
    fn unavailable(recorded: Vec<u8>, reason: String) -> ReadBack {
        ReadBack {
            recorded,
            block: None,
            note: format!(
                "; this run names no read-back path: {reason}. The complete output is only in \
                 the result's blob, which is addressed by digest rather than by a path"
            ),
        }
    }
    let Ok(mut envelope) = serde_json::from_slice::<Value>(&recorded) else {
        return unavailable(
            recorded,
            "the recorded result is not the JSON envelope this tool writes".to_string(),
        );
    };
    let cursor = envelope
        .get("preview")
        .and_then(|preview| preview.get("headChars"))
        .and_then(Value::as_u64)
        .and_then(|chars| usize::try_from(chars).ok());
    let Some(cursor) = cursor else {
        return unavailable(
            recorded,
            "the recorded result carries no preview cursor".to_string(),
        );
    };
    let body = match (
        envelope.get("stdoutText").and_then(Value::as_str),
        envelope.get("stderrText").and_then(Value::as_str),
    ) {
        (Some(stdout), Some(stderr)) => exec_body(stdout, stderr),
        _ => {
            return unavailable(
                recorded,
                "the recorded result does not carry both streams as text".to_string(),
            )
        }
    };
    if body.is_empty() {
        return unavailable(recorded, "the recorded body is empty".to_string());
    }
    let landed = match scratch::land_tool_output(workspace, body.as_bytes()) {
        Ok(landed) => landed,
        Err(refusal) => {
            return ReadBack {
                recorded,
                block: None,
                note: format!("; {}", refusal.reason),
            }
        }
    };
    // The cursor is in characters of the body, which is what the file holds, so it survives the
    // trip; it is clamped because redaction can shorten the text the preview measured.
    let total_chars = body.chars().count();
    let cursor = cursor.min(total_chars);
    let byte = char_offset_to_byte(&body, cursor);
    let next_line = (cursor < total_chars).then(|| 1 + body[..byte].matches('\n').count());
    // The read-back pointer is independent of the host's configured fs.read limits.
    let by_char = next_line.is_some_and(|line| {
        let start = body[..byte].rfind('\n').map_or(0, |end| end + 1);
        body[start..]
            .split_terminator('\n')
            .enumerate()
            .any(|(index, text)| {
                let prefix = format!("{}{LINE_PREFIX_ARROW}", line + index);
                let usage = AnswerUsage {
                    chars: (prefix.chars().count() + text.chars().count()) as u64,
                    bytes: (prefix.len() + text.len()) as u64,
                    billed: billed_bytes_of(&prefix) + billed_bytes_of(text),
                };
                ReadCeiling::exceeded(
                    usage,
                    ReadLimits {
                        max_chars: MIN_READ_MAX_CHARS,
                        max_tokens: MIN_READ_MAX_TOKENS,
                    },
                )
                .is_some()
            })
    });
    let next_line = next_line.filter(|_| !by_char);
    let short_digest = landed
        .sha256
        .rsplit(':')
        .next()
        .unwrap_or(&landed.sha256)
        .chars()
        .take(12)
        .collect::<String>();

    let mut entry = serde_json::Map::new();
    entry.insert("path".to_string(), json!(landed.path.as_str()));
    entry.insert("bytes".to_string(), json!(landed.bytes));
    entry.insert("sha256".to_string(), json!(landed.sha256));
    entry.insert("encoding".to_string(), json!("utf-8"));
    entry.insert("nextStartChar".to_string(), json!(cursor));
    entry.insert(
        "nextStartLine".to_string(),
        next_line.map_or(Value::Null, |line| json!(line)),
    );
    // The blob at `outputRef` has no paging API; the scratch file holds the text the cursor addresses.
    entry.insert(
        "cursorBasis".to_string(),
        json!(
            "characters of the recorded body, which is what this file holds; the blob at \
             outputRef has no byte offsets to page, so read bytes back from this path"
        ),
    );
    // The pointer as a call, in the same shape `fs.read` answers with, so continuing needs no
    // reconstruction of arguments — and so the cursor is a thing the model can hand to a tool
    // rather than a number it has to interpret.
    entry.insert(
        "continuation".to_string(),
        match next_line {
            Some(line) => json!({
                "tool": "fs.read",
                "arguments": {"path": landed.path.as_str(), "startLine": line},
            }),
            None if by_char => json!({
                "tool": "doc.read",
                "arguments": {"path": landed.path.as_str(), "startChar": cursor},
            }),
            None => Value::Null,
        },
    );
    if by_char {
        entry.insert("continuationNote".to_string(), json!(
            "fs.read cannot continue by line reliably here; use the doc.read character window on this log"
        ));
    }
    if !landed.dropped.is_empty() {
        entry.insert("retentionDropped".to_string(), json!(landed.dropped));
    }
    if let Some(excess) = &landed.over_ceiling {
        entry.insert("overCeiling".to_string(), json!(excess));
    }
    // A stream that was not UTF-8 is recorded byte-for-byte in Latin-1, so the file holds those
    // characters encoded as UTF-8 and *not* the program's raw bytes. The envelope's own per-
    // stream `sha256` still describes the raw bytes; saying which one the file is saves a reader
    // from comparing two digests that were never going to match.
    let latin1: Vec<&str> = ["stdout", "stderr"]
        .into_iter()
        .filter(|stream| {
            envelope
                .get(*stream)
                .and_then(|block| block.get("encoding"))
                .and_then(Value::as_str)
                != Some("utf-8")
        })
        .collect();
    if !latin1.is_empty() {
        entry.insert(
            "note".to_string(),
            json!(format!(
                "this file is the recorded text, not the program's raw bytes: {} was not UTF-8 \
                 and is recorded in Latin-1, so compare the raw bytes against that stream's own \
                 sha256 in this envelope rather than against this file's",
                latin1.join(" and ")
            )),
        );
    }
    let block = Value::Object(entry);
    // The block sits at the top level, beside `preview`, where the delivery layer's head cut
    // still reaches it: the preview block is fitted inside the inline budget, and this follows
    // it rather than two megabytes of escaped stream.
    if let Some(fields) = envelope.as_object_mut() {
        fields.insert(READ_BACK_KEY.to_string(), block.clone());
    }
    let patched = match serde_json::to_vec(&envelope) {
        Ok(bytes) => bytes,
        // The block could not be added to the envelope, so the landing is not a path the model
        // can reach: the envelope as recorded is returned and the summary says why.
        Err(error) => {
            return unavailable(
                recorded,
                format!("the read-back block could not be added to the envelope ({error})"),
            )
        }
    };

    let mut note = match next_line {
        Some(line) => format!(
            "; the complete output is at {} ({} byte(s), sha256 {short_digest}); the part this \
             answer omitted starts at character {cursor}, which is line {line} of that file — \
             read it with fs.read path={} startLine={line}, no need to run the command again",
            landed.path, landed.bytes, landed.path
        ),
        None if by_char => format!(
            "; the complete output is at {} ({} byte(s), sha256 {short_digest}); fs.read cannot \
             continue by line reliably here; use doc.read on that log with startChar={cursor}",
            landed.path, landed.bytes
        ),
        None => format!(
            "; the complete output is at {} ({} byte(s), sha256 {short_digest}); this answer \
             already shows all of it, and fs.read on that path re-reads it",
            landed.path, landed.bytes
        ),
    };
    if !landed.dropped.is_empty() {
        // Named, not counted: a model whose cursor was evicted has to be able to see that it
        // was, and a count alone would leave it re-reading a 404 without a reason.
        let named: Vec<&str> = landed.dropped.iter().take(4).map(String::as_str).collect();
        note.push_str(&format!(
            "; the scratchpad's retention policy removed {} file(s) to stay in bounds: {}{}",
            landed.dropped.len(),
            named.join(", "),
            if landed.dropped.len() > named.len() {
                ", ..."
            } else {
                ""
            }
        ));
    }
    if let Some(excess) = &landed.over_ceiling {
        note.push_str(&format!("; {excess}"));
    }
    ReadBack {
        recorded: patched,
        block: Some(block),
        note,
    }
}

/// What a call asked to run: the program's argument list verbatim and how its time is bounded.
///
/// This is the single place the two arguments are read. `prepare` and `execute` both go
/// through it, so the schema's declared shape and the child's actual argument list are
/// the same rule rather than two readings of one field — with `filter_map` a
/// non-string element reached the program as if the caller had never written it, and an
/// `args` that was not an array became an empty list, so the process ran a *different*
/// command than the one that was approved.
fn exec_arguments(
    arguments: &Value,
    default_idle_ms: u64,
) -> Result<(Vec<String>, ExecTimePolicy), ToolError> {
    if let Some(value) = arguments.get("args") {
        if !matches!(value, Value::Array(_) | Value::Null) {
            return Err(ToolError::invalid_input(format!(
                "args must be an array of strings, one element per argument; it is {value}. A \
                 single string is not split, because the caller cannot see where the split \
                 would land and the approved command would not be the one that runs — write \
                 each argument as its own element."
            )));
        }
    }
    let mut args = Vec::new();
    if let Some(Value::Array(values)) = arguments.get("args") {
        for (index, value) in values.iter().enumerate() {
            let Some(text) = value.as_str() else {
                return Err(ToolError::invalid_input(format!(
                    "args[{index}] must be a string; it is {value}. Nothing is dropped or \
                     re-joined: a program run with an argument the caller did not write is not \
                     the call that was approved."
                )));
            };
            args.push(text.to_string());
        }
    }
    let time_policy = match arguments.get("timeoutMs") {
        None | Some(Value::Null) => ExecTimePolicy {
            explicit_deadline: None,
            idle: Some(Duration::from_millis(default_idle_ms)),
        },
        Some(value) => match value.as_u64() {
            Some(ms) if ms >= EXEC_TIMEOUT_MIN_MS => ExecTimePolicy {
                explicit_deadline: Some(Duration::from_millis(ms)),
                idle: None,
            },
            _ => {
                return Err(ToolError::invalid_input(format!(
                    "timeoutMs must be a positive whole number of milliseconds; it is {value}. \
                     A value outside that shape is refused rather than replaced by the default, \
                     so the deadline the answer reports is the deadline the call asked for."
                )))
            }
        },
    };
    Ok((args, time_policy))
}

/// The command every process-starting tool builds, so there is one environment rule.
///
/// The child does not inherit this process's environment (D4.5-A3): an approved program could
/// otherwise print the provider key the harness reads, or any `*_SECRET` the operator exported.
/// `env_clear` + an explicit allow-list is the upstream reference's rule
/// (`dim-agent-capabilities::host_platform`, "nothing is inherited"); the list lives in
/// `pet_kernel::exec_env` together with the predicate the verifier already uses.
///
/// One function rather than two, because two is how `exec.start` would end up handing a child
/// what `exec.run` refuses to hand it.
pub(crate) fn spawn_command(program: &str, args: &[String], cwd: &str) -> std::process::Command {
    use std::process::{Command, Stdio};
    // The record keeps `C:/...`; the spawn call needs the OS-native separators.
    let mut command = Command::new(pet_kernel::paths::native_path(program));
    command
        .args(args)
        .current_dir(pet_kernel::paths::native_path(cwd))
        .env_clear()
        .envs(pet_kernel::exec_env::exec_environment())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .stdin(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(process_tree::ProcessTree::creation_flags());
    }
    command
}

#[cfg(test)]
mod resume_failure_probe {
    use std::sync::Mutex;

    static TARGET_CWD: Mutex<Option<String>> = Mutex::new(None);

    pub(crate) fn arm(cwd: &str) {
        let display = pet_kernel::paths::display_path(std::path::Path::new(cwd));
        *TARGET_CWD
            .lock()
            .unwrap_or_else(|poison| poison.into_inner()) = Some(display);
    }

    pub(crate) fn take(cwd: &str) -> Option<String> {
        let display = pet_kernel::paths::display_path(std::path::Path::new(cwd));
        let mut target = TARGET_CWD
            .lock()
            .unwrap_or_else(|poison| poison.into_inner());
        if target.as_deref() == Some(display.as_str()) {
            target.take().map(|_| {
                "the started process could not be resumed: injected resume failure".to_string()
            })
        } else {
            None
        }
    }
}

fn run_child(
    program: &str,
    args: &[String],
    cwd: &str,
    time_policy: ExecTimePolicy,
    budget: usize,
    workspace: &str,
    cancel: &CancelToken,
) -> ToolExecution {
    // The tree the child will be a member of is built *before* the spawn, and the child is
    // created suspended, so there is no window in which it — or anything it starts — runs
    // outside the container that a kill has to reach.
    let (mut tree, tree_unavailable) = process_tree::ProcessTree::new();
    let mut command = spawn_command(program, args, cwd);
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(error) => {
            return ToolExecution {
                outcome: Outcome::Failed,
                summary: format!("spawn failed: {error}"),
                output: None,
                output_digest: None,
                exit_code: None,
                error_class: Some(ErrorClass::ExternalError),
                truncated: false,
                execution_quiescent: true,
                side_effect_started: false,
                details: None,
            }
        }
    };
    // A child that cannot join the tree is not run under a weaker claim silently: the
    // reason travels into the answer. A child that cannot be *resumed* is refused, because a
    // process suspended for ever is worse than a refused call.
    #[cfg(test)]
    let attached = match resume_failure_probe::take(cwd) {
        Some(error) => Err(error),
        None => tree.attach(&child),
    };
    #[cfg(not(test))]
    let attached = tree.attach(&child);
    let tree_unavailable = match attached {
        Ok(process_tree::Attached::InJob) => tree_unavailable,
        Ok(process_tree::Attached::WithoutJob(reason)) => Some(tree_unavailable.unwrap_or(reason)),
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            return ToolExecution {
                outcome: Outcome::Failed,
                summary: format!("{error}; nothing was left running"),
                output: None,
                output_digest: None,
                exit_code: None,
                error_class: Some(ErrorClass::InternalError),
                truncated: false,
                execution_quiescent: true,
                // The OS process was created suspended, but the program was never
                // resumed, so the user program did not execute any side effect.
                side_effect_started: false,
                details: None,
            };
        }
    };
    // The pipes are drained by their own threads from here on, so a program that writes
    // more than one pipe buffer keeps running instead of deadlocking against this loop.
    let readers = (
        child
            .stdout
            .take()
            .map(|pipe| spawn_stream_reader(Box::new(pipe), EXEC_CAPTURE_LIMIT_BYTES)),
        child
            .stderr
            .take()
            .map(|pipe| spawn_stream_reader(Box::new(pipe), EXEC_CAPTURE_LIMIT_BYTES)),
    );
    let started_at = Instant::now();
    let mut watch = ExecIdleWatch::new(time_policy, started_at);
    let mut interrupted_for: Option<ExecInterruption> = None;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {}
            Err(error) => {
                let _ = tree.terminate();
                let _ = child.kill();
                let _ = child.wait();
                return ToolExecution {
                    outcome: Outcome::OutcomeUnknown,
                    summary: format!("wait failed after the child started: {error}"),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(ErrorClass::InternalError),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: true,
                    details: None,
                };
            }
        }
        let observed =
            [&readers.0, &readers.1]
                .into_iter()
                .flatten()
                .fold(0u64, |total, (stream, _)| {
                    let observed = match stream.lock() {
                        Ok(stream) => stream.observed,
                        Err(poisoned) => poisoned.into_inner().observed,
                    };
                    total.saturating_add(observed)
                });
        let activity = tree.activity();
        let sample = ExecActivitySample {
            observed_bytes: observed,
            active_processes: activity.active,
            cpu_time: activity.cpu_time,
        };
        let stop_reason = watch.observe(Instant::now(), sample);
        // Cancellation is checked before any time limit: a user stop wins over an idle window
        // or deadline that happens to expire on the same poll.
        if cancel.is_cancelled() {
            interrupted_for = Some(ExecInterruption::Cancelled);
            break;
        }
        if let Some(reason) = stop_reason {
            interrupted_for = Some(match reason {
                ExecStopReason::Timeout => ExecInterruption::Timeout,
                ExecStopReason::IdleTimeout => ExecInterruption::IdleTimeout {
                    window_ms: time_policy
                        .idle
                        .map(|idle| idle.as_millis() as u64)
                        .unwrap_or_default(),
                },
            });
            break;
        }
        std::thread::sleep(Duration::from_millis(20));
    }

    // The kill is asked for here, once, on the container rather than on the direct child:
    // terminating the job reaches everything the child started, and a platform without a
    // job falls back to the tree walk it always had.
    let mut termination_requested = false;
    if interrupted_for.is_some() {
        termination_requested = if tree.job_assigned() {
            tree.terminate()
        } else {
            kill_tree(child.id())
        };
    }

    // Reaping is the proof the *direct* child is gone; it is not the proof the tree is,
    // which is why the job is asked as well below.
    let reap_deadline = Instant::now() + Duration::from_secs(2);
    let mut exit_status = None;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                exit_status = Some(status);
                break;
            }
            Ok(None) => {
                if Instant::now() >= reap_deadline {
                    break;
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(_) => break,
        }
    }
    // A command that exits while something it started keeps running left an unregistered
    // background process. There is no capability that means "leave this running", so the
    // leftovers are stopped and counted — the answer states how many there were.
    let mut leftover_processes = 0u32;
    if exit_status.is_some() {
        if let Some(active) = tree.active() {
            if active > 0 {
                leftover_processes = active;
                termination_requested |= tree.terminate();
            }
        }
    }
    let active_processes = tree.wait_empty();
    let exit_code = exit_status.and_then(|status| status.code()).map(i64::from);
    let duration_ms = started_at.elapsed().as_millis() as u64;

    // The readers are bounded and already running, so waiting for them cannot block on
    // an unread pipe: a surviving descendant would cost the grace at most, and the stream
    // then says it never reached end of stream instead of the bytes being dropped on the
    // floor. With the tree stopped, end of stream is the expected outcome — a stream that
    // still has not reached it means something outside the tree holds the write end.
    let (stdout, stdout_drained) = match readers.0 {
        Some(reader) => collect_stream(reader),
        None => (CapturedStream::default(), true),
    };
    let (stderr, stderr_drained) = match readers.1 {
        Some(reader) => collect_stream(reader),
        None => (CapturedStream::default(), true),
    };
    let readers_drained = stdout_drained && stderr_drained;
    let facts = process_tree::TreeFacts {
        job_assigned: tree.job_assigned(),
        termination_requested,
        leftover_processes,
        active_processes,
        unavailable: tree_unavailable.clone(),
        readers_drained,
    };
    let quiescent = exit_status.is_some() && facts.confirmed() && readers_drained;

    let outcome = match interrupted_for {
        Some(_) if quiescent => Outcome::CancelledQuiescent,
        Some(_) => Outcome::OutcomeUnknown,
        None if exit_code == Some(0) => Outcome::Succeeded,
        None => Outcome::Failed,
    };
    let mut capture = ExecCapture {
        program,
        exit_code,
        outcome,
        interrupted: interrupted_for.map(ExecInterruption::label),
        duration_ms,
        stdout,
        stderr,
    };
    let (output, truncated) = exec_envelope(&mut capture, budget);
    // Everything the program wrote is redacted **here**, before it becomes a durable
    // event, a blob, part of the next provider request or a line in the UI (D4.5-A3).
    // Redacting later — at the UI — would already have written the credential into the
    // store and quoted it to the model.
    let (output_text, hidden) = redact_captured(&String::from_utf8_lossy(&output));
    let mut output = output_text.into_bytes();
    // An answer that is not the whole output gets a path the model can read the rest from:
    // the complete capture lands inside the workspace and the recorded envelope names it. This
    // happens after redaction, so what lands on disk is the text the answer was allowed to
    // carry, and before the digest, so the digest still describes the bytes that are recorded.
    let mut read_back_block: Option<Value> = None;
    let mut read_back_note = String::new();
    if truncated {
        let attached = attach_read_back(output, workspace);
        output = attached.recorded;
        read_back_block = attached.block;
        read_back_note = attached.note;
    }
    let digest = sha256_digest(&output);
    let mut summary = format!(
        "exit {exit_code:?}; stdout {} byte(s), stderr {} byte(s) captured (sha256 {})",
        capture.stdout.observed,
        capture.stderr.observed,
        &digest[7..19]
    );
    if capture.stdout.dropped() + capture.stderr.dropped() > 0 {
        summary.push_str(&format!(
            "; {} byte(s) were counted but not kept (capture limit {} byte(s), recorded ceiling \
             {} byte(s))",
            capture.stdout.dropped() + capture.stderr.dropped(),
            EXEC_CAPTURE_LIMIT_BYTES,
            EXEC_RECORDED_LIMIT_BYTES
        ));
    }
    if !capture.stdout.reached_eof || !capture.stderr.reached_eof {
        summary.push_str("; a stream did not reach end of stream, so its capture is partial");
    }
    if hidden > 0 {
        // "Something was hidden" is a fact about the answer, not a detail to drop: a
        // silently cleaned record would claim the program printed nothing of the sort.
        summary.push_str(&format!(
            "; {hidden} credential-shaped fragment(s) were hidden from the recorded output"
        ));
    }
    // What became of the tree is part of the answer, not a log line: "exit 0" on its own
    // reads as "nothing is running now", and that is only true when the tree is empty.
    if facts.leftover_processes > 0 {
        summary.push_str(&format!(
            "; the command left {} process(es) running after it exited, which was terminated \
             — a background process has to be an explicit capability, not an unregistered \
             descendant",
            facts.leftover_processes
        ));
    }
    if !facts.confirmed() {
        // Two different facts, two different sentences: "processes are still in it" is a
        // count, "this platform cannot enumerate it" is an absence of evidence. Merging
        // them into one "an unknown number of processes still in it" claims the first
        // while only having the second.
        let detail = match facts.active_processes {
            Some(active) => format!("{active} process(es) still in it"),
            None => {
                "this platform cannot enumerate the tree, so nothing proves it empty".to_string()
            }
        };
        summary.push_str(&format!(
            "; the process tree could not be confirmed empty ({detail})"
        ));
    }
    if let Some(reason) = &facts.unavailable {
        summary.push_str(&format!("; {reason}"));
    }
    if let Some(interruption) = interrupted_for {
        summary = format!("{}: {summary}", interruption.summary_prefix());
    }
    if !read_back_note.is_empty() {
        summary.push_str(&read_back_note);
    }

    let mut details = serde_json::Map::new();
    details.insert(PROCESS_TREE_KEY.to_string(), facts.to_json());
    if let Some(block) = read_back_block {
        // The same object the envelope carries: one fact, two readers (the model reads the
        // envelope, the ledger reads the details), never two answers to one question.
        details.insert(READ_BACK_KEY.to_string(), block);
    }

    ToolExecution {
        outcome,
        summary,
        output: Some(output),
        output_digest: Some(digest),
        exit_code,
        error_class: match interrupted_for {
            Some(ExecInterruption::Timeout | ExecInterruption::IdleTimeout { .. }) => {
                Some(ErrorClass::Timeout)
            }
            Some(ExecInterruption::Cancelled) => Some(ErrorClass::Cancelled),
            None if outcome == Outcome::Succeeded => None,
            None => Some(ErrorClass::ExternalError),
        },
        truncated,
        execution_quiescent: quiescent,
        side_effect_started: true,
        details: Some(Value::Object(details)),
    }
}

/// Terminates a tree by walking it from the direct child: `cmd /c ping` leaves
/// `ping` running and holding the stdout pipe, which would make the caller block
/// for the child's natural lifetime.
///
/// A `false` return is the tool's own request failing — the caller must not read it as
/// "the tree is gone". On Windows this is only the fallback for a run whose job could not
/// be created; the job is the path that can also *confirm* the tree is empty.
fn kill_tree(pid: u32) -> bool {
    #[cfg(windows)]
    {
        match resolve_program("taskkill") {
            Some(taskkill) => std::process::Command::new(pet_kernel::paths::native_path(&taskkill))
                .args(["/PID", &pid.to_string(), "/T", "/F"])
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .status()
                .map(|status| status.success())
                .unwrap_or(false),
            None => false,
        }
    }
    #[cfg(not(windows))]
    {
        // Without a process group a grandchild survives; the outcome record says
        // so instead of pretending the tree is gone.
        let _ = pid;
        false
    }
}

/// Resolves a program to an absolute path using PATH, never letting the OS pick
/// a bare name at spawn time (P36).
/// The directory a command runs in.
///
/// Default is the turn's workspace, never the harness process's own working
/// directory: a service started by a desktop host sits in whatever directory that host
/// happened to have, so "relative to nothing in particular" was where a command's
/// relative output used to land. An explicit `cwd` is accepted only inside the
/// workspace — outside it, a relative path in the command would write past the fence
/// (`permission.md` P37), so the call is refused before anything runs. In the tier that
/// puts this machine in reach (`ctx.outside_workspace`) the same directory is accepted,
/// for the same reason the tier exists.
fn resolve_cwd(arguments: &Value, ctx: &ToolContext) -> Result<String, ToolError> {
    let workspace = workspace_text(ctx);
    let requested = match arguments.get("cwd") {
        None | Some(Value::Null) => return Ok(workspace),
        Some(Value::String(text)) => text.clone(),
        Some(_) => return Err(ToolError::invalid_input("cwd must be a string")),
    };
    // The same rule the file tools follow: absolute as given, relative against the
    // workspace root, a `..` climb refused. `cwd: "."` is what a real model sends.
    let resolved =
        pet_kernel::paths::resolve_against_workspace(&workspace, &requested).map_err(|reason| {
            ToolError::invalid_input(format!(
                "cwd is not usable as a target: {reason} (got {requested:?}); the workspace \
                 root is {workspace}"
            ))
        })?;
    let normalized = normalize_tool_path(&resolved).map_err(|reason| {
        ToolError::invalid_input(format!(
            "cwd is not usable as a target: {reason}. Write the path with forward slashes, \
             for example D:/work or a path relative to the workspace root (got {requested:?})"
        ))
    })?;
    let case_insensitive = cfg!(windows);
    let (workspace_key, cwd_key) = if case_insensitive {
        (workspace.to_lowercase(), normalized.to_lowercase())
    } else {
        (workspace.clone(), normalized.clone())
    };
    let inside = cwd_key == workspace_key
        || cwd_key
            .strip_prefix(workspace_key.trim_end_matches('/'))
            .map(|rest| rest.starts_with('/'))
            .unwrap_or(false);
    // The reach is the operator's, not this function's: in the tier that says this machine
    // is in scope, a command may run anywhere it can name. Everything the resolver above
    // already refuses stays refused — an unparseable or unnormalizable path is not a
    // location at all, and opening the fence does not make it one.
    if !inside && !ctx.outside_workspace {
        return Err(ToolError::invalid_input(format!(
            "cwd {normalized} is outside the workspace {workspace}; a command must run inside \
             the fence, because that is where its relative paths start"
        )));
    }
    Ok(normalized)
}

/// The workspace as the tools record it: absolute, prefix-free, forward slashes.
fn workspace_text(ctx: &ToolContext) -> String {
    pet_kernel::paths::display_path(&ctx.workspace_root)
}

pub fn resolve_program(program: &str) -> Option<String> {
    let candidate = PathBuf::from(program);
    if candidate.is_absolute() {
        return candidate
            .canonicalize()
            .ok()
            .map(|path| pet_kernel::paths::display_path(&path));
    }
    let extensions: Vec<String> = if cfg!(windows) {
        let pathext = std::env::var("PATHEXT").unwrap_or_else(|_| ".EXE;.CMD;.BAT".to_string());
        pathext
            .split(';')
            .filter(|extension| !extension.is_empty())
            .map(|extension| extension.to_lowercase())
            .collect()
    } else {
        vec![String::new()]
    };
    let path = std::env::var_os("PATH")?;
    for entry in std::env::split_paths(&path) {
        for extension in &extensions {
            let mut candidate = entry.join(program);
            if !extension.is_empty() && !program.to_lowercase().ends_with(extension.as_str()) {
                candidate = entry.join(format!("{program}{extension}"));
            }
            if candidate.is_file() {
                if let Ok(canonical) = candidate.canonicalize() {
                    return Some(pet_kernel::paths::display_path(&canonical));
                }
            }
        }
    }
    None
}

// ---------------------------------------------------------------------------
// slow probe (test-only surface, still a real tool)
// ---------------------------------------------------------------------------

/// The deadline `test.sleep` declares, and therefore the longest sleep it accepts.
const SLOW_PROBE_MAX_MS: u64 = 60_000;

/// Sleeps for a bounded time. Used by the harness tests to hold a turn open long
/// enough to cancel it or to kill the process mid-execution.
///
/// It is registered by [`test_registry`] and by nothing else: a probe that exists so a test
/// can interrupt a turn is not a capability a production turn may name. Its `ms` is bounded
/// by the deadline its own descriptor declares — an unbounded sleep would be a tool that
/// outlives the promise printed beside it.
pub struct SlowProbe;

impl Default for SlowProbe {
    fn default() -> Self {
        SlowProbe
    }
}

impl SlowProbe {
    pub fn new() -> SlowProbe {
        SlowProbe
    }
}

impl Tool for SlowProbe {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "test.sleep".to_string(),
            implementation_version: "2".to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: SLOW_PROBE_MAX_MS,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::None,
            description: "Sleep for the given number of milliseconds (test surface).".to_string(),
            parameters: json!({
                "type": "object",
                "required": ["ms"],
                "properties": {"ms": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": SLOW_PROBE_MAX_MS,
                    "description": format!(
                        "How long to hold the turn open, in milliseconds, at most \
                         {SLOW_PROBE_MAX_MS} — the deadline the descriptor declares is also \
                         the refusal boundary, so a longer sleep is refused rather than cut \
                         short."
                    )
                }}
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let ms = arguments
            .get("ms")
            .and_then(|value| value.as_u64())
            .ok_or_else(|| ToolError::invalid_input("ms must be an integer"))?;
        // The descriptor's timeout is a promise about this tool, so the sleep is bounded by
        // the same number: accepting a longer `ms` left the tool running past the deadline
        // printed next to it.
        if ms > SLOW_PROBE_MAX_MS {
            return Err(ToolError::invalid_input(format!(
                "ms must be between 0 and {SLOW_PROBE_MAX_MS}: the descriptor declares a \
                 {SLOW_PROBE_MAX_MS} ms deadline, so a longer sleep is refused instead of \
                 being cut short (got {ms})"
            )));
        }
        let observation = TargetObservation {
            normalized: format!("sleep:{ms}"),
            target_kind: TargetKind::Unknown,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(format!("sleep:{ms}")),
        };
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        _ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let ms = prepared
                .arguments
                .get("ms")
                .and_then(|value| value.as_u64())
                .unwrap_or(0);
            let deadline = Instant::now() + Duration::from_millis(ms);
            while Instant::now() < deadline {
                if cancel.is_cancelled() {
                    return ToolExecution {
                        outcome: Outcome::CancelledQuiescent,
                        summary: "cancelled during sleep".to_string(),
                        output: None,
                        output_digest: None,
                        exit_code: None,
                        error_class: Some(ErrorClass::Cancelled),
                        truncated: false,
                        execution_quiescent: true,
                        side_effect_started: false,
                        details: None,
                    };
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            ToolExecution::succeeded("slept", format!("slept {ms}ms").into_bytes())
        })
    }
}

// ---------------------------------------------------------------------------
// gate probe (test-only surface, still a real tool)
// ---------------------------------------------------------------------------

/// The deadline `test.gate` declares, and therefore how long it waits for its release.
const GATE_PROBE_MAX_MS: u64 = 120_000;

/// Holds a turn open until the loopback endpoint the test named lets it go.
///
/// [`SlowProbe`] holds a turn for a duration the *script* chose, so a test that has work to
/// do while the turn is open has to guess that duration before it starts — long enough for
/// the slowest machine. That guess is what once made one test file take minutes, and on a
/// slow runner it is still a guess. This probe hands both edges to the test instead: it
/// dials `127.0.0.1:<port>`, writes `armed` (the turn is now provably held), and blocks
/// until the endpoint sends one byte back (the test has finished what needed the turn
/// alive). No duration is named anywhere, so nothing here depends on how fast the machine is.
///
/// Only a port is accepted, never a host: a test tool must not be pointable at anything but
/// this machine.
pub struct GateProbe;

impl Default for GateProbe {
    fn default() -> Self {
        GateProbe
    }
}

impl GateProbe {
    pub fn new() -> GateProbe {
        GateProbe
    }
}

/// What the gate learned while it waited.
enum GateWait {
    /// The endpoint wrote; the turn may continue.
    Released,
    /// The turn was cancelled while the gate held it.
    Cancelled,
    /// Nobody released the gate before the declared deadline.
    TimedOut,
    /// The endpoint went away, or could not be reached.
    Lost(String),
}

impl GateWait {
    fn into_execution(self, address: &str) -> ToolExecution {
        match self {
            GateWait::Released => ToolExecution::succeeded("released", b"released".to_vec()),
            GateWait::Cancelled => ToolExecution {
                outcome: Outcome::CancelledQuiescent,
                summary: "cancelled while holding the gate".to_string(),
                output: None,
                output_digest: None,
                exit_code: None,
                error_class: Some(ErrorClass::Cancelled),
                truncated: false,
                execution_quiescent: true,
                side_effect_started: false,
                details: None,
            },
            GateWait::TimedOut => ToolExecution::not_started(
                ErrorClass::Timeout,
                format!("nobody released the gate on {address} within {GATE_PROBE_MAX_MS} ms"),
            ),
            GateWait::Lost(message) => ToolExecution::not_started(
                ErrorClass::ExternalError,
                format!("test.gate lost {address}: {message}"),
            ),
        }
    }
}

impl Tool for GateProbe {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "test.gate".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: GATE_PROBE_MAX_MS,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::None,
            description: "Hold the turn open until the test endpoint on this loopback port \
                          releases it (test surface)."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["port"],
                "properties": {"port": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 65535,
                    "description": "The loopback port a test is listening on. The tool \
                                    connects to it, writes `armed`, and waits for one byte \
                                    back — the descriptor's deadline is the most it waits."
                }}
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let port = arguments
            .get("port")
            .and_then(|value| value.as_u64())
            .ok_or_else(|| ToolError::invalid_input("port must be an integer"))?;
        if !(1..=65_535).contains(&port) {
            return Err(ToolError::invalid_input(format!(
                "port must be between 1 and 65535 (got {port}): the gate dials loopback only"
            )));
        }
        let observation = TargetObservation {
            normalized: format!("gate:{port}"),
            target_kind: TargetKind::Unknown,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(format!("gate:{port}")),
        };
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation,
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        _ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let port = prepared
                .arguments
                .get("port")
                .and_then(|value| value.as_u64())
                .unwrap_or(0);
            let address = format!("127.0.0.1:{port}");
            match tokio::net::TcpStream::connect(address.as_str()).await {
                Ok(stream) => wait_for_release(stream, cancel)
                    .await
                    .into_execution(&address),
                Err(error) => {
                    GateWait::Lost(format!("could not reach it: {error}")).into_execution(&address)
                }
            }
        })
    }
}

/// Announces the gate and waits for its release, or for the turn to be cancelled.
async fn wait_for_release(mut stream: tokio::net::TcpStream, cancel: CancelToken) -> GateWait {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    if let Err(error) = stream.write_all(b"armed\n").await {
        return GateWait::Lost(format!("could not announce `armed`: {error}"));
    }
    // One byte, not a duration: the endpoint says go or it does not.
    let mut release = [0u8; 1];
    let read = stream.read(&mut release);
    let waited = tokio::select! {
        _ = cancel.cancelled() => return GateWait::Cancelled,
        result = tokio::time::timeout(Duration::from_millis(GATE_PROBE_MAX_MS), read) => result,
    };
    match waited {
        Err(_) => GateWait::TimedOut,
        Ok(Err(error)) => GateWait::Lost(format!("could not read the release: {error}")),
        Ok(Ok(0)) => GateWait::Lost("the endpoint closed without releasing the gate".to_string()),
        Ok(Ok(_)) => GateWait::Released,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::Identity;

    fn context(root: &Path, operation: &str) -> ToolContext {
        ToolContext {
            identity: Identity::new(
                "profile:p",
                "instance:i",
                1,
                "backend:b",
                "session:s",
                "branch:br",
            )
            .with_turn("turn:t1")
            .with_operation(operation),
            workspace_root: root.to_path_buf(),
            permission_revision: 1,
            non_interactive: true,
            // A fixture that never states it is a fenced fixture: the fence is the
            // default, and the open context is built explicitly where a test wants one.
            outside_workspace: false,
        }
    }

    fn temp_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "pet-tools-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("temp dir");
        dir
    }

    fn normalized(path: &Path) -> String {
        pet_kernel::paths::display_path(path)
    }

    #[tokio::test]
    async fn fs_write_observes_absence_then_presence() {
        let dir = temp_dir("write");
        let file = dir.join("note.txt");
        let args = json!({"path": normalized(&file), "content": "hello"});
        let ctx = context(&dir, "operation:o1");
        let tool = FsWrite;
        let prepared = tool.prepare(&args, &ctx).expect("prepare");
        assert_eq!(
            prepared
                .observation
                .as_ref()
                .expect("observation")
                .version_state,
            VersionState::Absent
        );
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded);
        assert_eq!(
            std::fs::read_to_string(&file).expect("file exists"),
            "hello"
        );

        let prepared = tool.prepare(&args, &ctx).expect("prepare again");
        assert_eq!(
            prepared
                .observation
                .as_ref()
                .expect("observation")
                .version_state,
            VersionState::Present
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `output_digest` says one thing on every tool: the digest of the bytes the tool
    /// recorded as its output.
    ///
    /// It used to mean two things. `exec.run`, `fs.read` and `fs.list` followed the rule
    /// through [`ToolExecution::succeeded`]; `fs.write` overwrote it with the digest of
    /// the *written content*, which is not the output (its output is the `sha256:…` line
    /// the caller reads). D4.5-A4 puts that digest on the durable `tool_result` as
    /// `outputDigest`, and a field whose meaning depends on which tool wrote it is a
    /// field no reader can use.
    #[tokio::test]
    async fn every_tool_digests_the_output_it_recorded() {
        let dir = temp_dir("output-digest");
        let file = dir.join("note.txt");
        let ctx = context(&dir, "operation:o1");
        let executions = [
            (
                "fs.write",
                FsWrite
                    .execute(
                        &FsWrite
                            .prepare(
                                &json!({"path": normalized(&file), "content": "hello"}),
                                &ctx,
                            )
                            .expect("prepare write"),
                        ctx.clone(),
                        CancelToken::new(),
                    )
                    .await,
            ),
            (
                "fs.read",
                FsRead::default()
                    .execute(
                        &FsRead::default()
                            .prepare(&json!({"path": normalized(&file)}), &ctx)
                            .expect("prepare read"),
                        ctx.clone(),
                        CancelToken::new(),
                    )
                    .await,
            ),
            (
                "fs.list",
                FsList
                    .execute(
                        &FsList
                            .prepare(&json!({"path": normalized(&dir)}), &ctx)
                            .expect("prepare list"),
                        ctx.clone(),
                        CancelToken::new(),
                    )
                    .await,
            ),
        ];
        for (name, execution) in executions {
            assert_eq!(execution.outcome, Outcome::Succeeded, "{name}");
            let output = execution
                .output
                .as_deref()
                .unwrap_or_else(|| panic!("{name} recorded output"));
            assert_eq!(
                execution.output_digest,
                Some(sha256_digest(output)),
                "{name}: the digest describes exactly the bytes that were recorded"
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn a_target_created_between_prepare_and_recheck_is_a_mismatch() {
        let dir = temp_dir("toctou-create");
        let file = dir.join("victim.txt");
        let args = json!({"path": normalized(&file), "content": "mine"});
        let ctx = context(&dir, "operation:o1");
        let tool = FsWrite;
        let prepared = tool.prepare(&args, &ctx).expect("prepare");
        std::fs::write(&file, "someone else's").expect("race");
        let recheck = tool.recheck(&prepared, &ctx).expect("recheck");
        assert!(!recheck.matched);
        assert_eq!(recheck.mismatch_class, Some(MismatchClass::TargetCreated));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn a_content_change_between_prepare_and_recheck_is_a_mismatch() {
        let dir = temp_dir("toctou-change");
        let file = dir.join("doc.txt");
        std::fs::write(&file, "original").expect("seed");
        let args = json!({"path": normalized(&file), "content": "replacement"});
        let ctx = context(&dir, "operation:o1");
        let tool = FsWrite;
        let prepared = tool.prepare(&args, &ctx).expect("prepare");
        std::fs::write(&file, "changed under us").expect("race");
        let recheck = tool.recheck(&prepared, &ctx).expect("recheck");
        assert!(!recheck.matched);
        assert_eq!(recheck.mismatch_class, Some(MismatchClass::ContentChanged));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn fs_read_returns_bytes_and_reports_missing_files() {
        let dir = temp_dir("read");
        let file = dir.join("data.bin");
        std::fs::write(&file, b"payload").expect("seed");
        let ctx = context(&dir, "operation:o1");
        let tool = FsRead::default();
        let prepared = tool
            .prepare(&json!({"path": normalized(&file)}), &ctx)
            .expect("prepare");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded);
        // The answer is the file's line with its real number in front of it: version 3 stopped
        // handing over bare bytes, because a bare byte window had no line numbers and quoting a
        // line then meant counting them by hand.
        assert_eq!(execution.output.as_deref(), Some("1→payload".as_bytes()));
        assert!(
            !execution.side_effect_started,
            "a read starts no side effect"
        );

        let missing = tool
            .prepare(&json!({"path": normalized(&dir.join("nope.txt"))}), &ctx)
            .expect("prepare missing");
        let execution = tool.execute(&missing, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Failed);
        assert_eq!(execution.error_class, Some(ErrorClass::NotFound));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The read fence, at the tool: a read of a path outside the declared workspace is
    /// refused at `prepare`, with an error that names both the resolved target and the
    /// fence root. The permission layer denies it as well (`HG-READ-SCOPE`); saying it
    /// here is what lets a model correct itself instead of retrying the same call.
    #[tokio::test]
    async fn fs_read_refuses_a_path_outside_the_workspace() {
        let workspace = temp_dir("read-fence-ws");
        let outside = temp_dir("read-fence-outside");
        let file = outside.join("secret.txt");
        std::fs::write(&file, b"outside").expect("seed");
        let ctx = context(&workspace, "operation:o1");
        let error = FsRead::default()
            .prepare(&json!({"path": normalized(&file)}), &ctx)
            .expect_err("a read outside the workspace must be refused");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(
            error.message.contains("outside the workspace"),
            "the error must name the fence: {}",
            error.message
        );
        assert!(
            error.message.contains("secret.txt"),
            "the error must name the target: {}",
            error.message
        );
        let _ = std::fs::remove_dir_all(&workspace);
        let _ = std::fs::remove_dir_all(&outside);
    }

    /// The same fence must not turn into a read ban: a file inside the workspace reads
    /// normally, including one in a subdirectory.
    #[tokio::test]
    async fn fs_read_still_reads_inside_the_workspace() {
        let workspace = temp_dir("read-fence-inside");
        let nested = workspace.join("notes");
        std::fs::create_dir_all(&nested).expect("nested");
        let file = nested.join("todo.txt");
        std::fs::write(&file, b"inside").expect("seed");
        let ctx = context(&workspace, "operation:o1");
        let prepared = FsRead::default()
            .prepare(&json!({"path": normalized(&file)}), &ctx)
            .expect("prepare");
        let execution = FsRead::default()
            .execute(&prepared, ctx, CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert_eq!(execution.output.as_deref(), Some("1→inside".as_bytes()));
        let _ = std::fs::remove_dir_all(&workspace);
    }

    /// `..` never reaches the permission layer: the resolver refuses a climb, so
    /// `workspace/../elsewhere` cannot be spelled into an inside-looking path. A `.`
    /// segment is no longer an error — it folds, which is what `./report.docx` means.
    #[test]
    fn a_dotdot_path_never_reaches_the_read_fence() {
        let workspace = temp_dir("read-fence-dotdot");
        let ctx = context(&workspace, "operation:o1");
        let climb = format!("{}/../elsewhere/secret.txt", normalized(&workspace));
        let error = FsRead::default()
            .prepare(&json!({"path": climb}), &ctx)
            .expect_err("a path that climbs out is refused before dispatch");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(
            error.message.to_lowercase().contains("climb")
                || error.message.contains("outside the workspace"),
            "{climb}: {}",
            error.message
        );

        // The same spelling with a `.` segment is a plain in-workspace path.
        let inside = format!("{}/./inside.txt", normalized(&workspace));
        let prepared = FsRead::default()
            .prepare(&json!({"path": inside}), &ctx)
            .expect("a `./` segment folds instead of failing");
        assert_eq!(
            prepared.target.normalized_target.as_deref(),
            Some(format!("{}/inside.txt", normalized(&workspace)).as_str())
        );
        let _ = std::fs::remove_dir_all(&workspace);
    }

    /// A junction inside the workspace is the escape a lexical prefix test cannot see:
    /// the string is inside, the object is not. The fence compares the *physical* path,
    /// so this is refused even though the argument looks like a workspace path.
    #[cfg(windows)]
    #[tokio::test]
    async fn a_junction_inside_the_workspace_does_not_read_outside_it() {
        let workspace = temp_dir("read-fence-junction-ws");
        let outside = temp_dir("read-fence-junction-outside");
        std::fs::write(outside.join("secret.txt"), b"outside").expect("seed");
        let link = workspace.join("link");
        let made = std::process::Command::new("cmd")
            .args(["/c", "mklink", "/J"])
            .arg(&link)
            .arg(&outside)
            .output()
            .map(|output| output.status.success())
            .unwrap_or(false);
        if !made {
            std::fs::remove_dir_all(&workspace).ok();
            std::fs::remove_dir_all(&outside).ok();
            eprintln!("skipping: this account cannot create junctions");
            return;
        }
        // `display_path` resolves the link, so the lexically-inside spelling has to be
        // built by hand: that is exactly what a model (or a junction) hands the tool.
        let smuggled = format!("{}/link/secret.txt", normalized(&workspace));
        assert!(
            smuggled.starts_with(&normalized(&workspace)),
            "the test must hand the tool a lexically-inside path ({smuggled})"
        );
        let ctx = context(&workspace, "operation:o1");
        let error = FsRead::default()
            .prepare(&json!({"path": smuggled}), &ctx)
            .expect_err("a junction that resolves outside the workspace must be refused");
        assert!(
            error.message.contains("outside the workspace"),
            "{}",
            error.message
        );
        let _ = std::fs::remove_dir(&link);
        let _ = std::fs::remove_dir_all(&workspace);
        let _ = std::fs::remove_dir_all(&outside);
    }

    /// `fs.list` used to observe the *lexical* path, so a junction inside the workspace
    /// listed a directory outside it. Listing is a read and takes the same fence.
    #[tokio::test]
    async fn fs_list_refuses_a_directory_outside_the_workspace() {
        let workspace = temp_dir("list-fence-ws");
        let outside = temp_dir("list-fence-outside");
        let ctx = context(&workspace, "operation:o1");
        let error = FsList
            .prepare(&json!({"path": normalized(&outside)}), &ctx)
            .expect_err("a listing outside the workspace must be refused");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(
            error.message.contains("outside the workspace"),
            "{}",
            error.message
        );
        let inside = FsList
            .prepare(&json!({"path": normalized(&workspace)}), &ctx)
            .expect("the workspace itself is listable");
        assert_eq!(
            inside.observation.as_ref().map(|o| o.normalized.clone()),
            Some(normalized(&workspace))
        );
        let _ = std::fs::remove_dir_all(&workspace);
        let _ = std::fs::remove_dir_all(&outside);
    }

    // -----------------------------------------------------------------------
    // fs.list / fs.search: the declared byte ceiling is the answer's ceiling
    // -----------------------------------------------------------------------

    /// Before the fix `fs.list` declared `max_output_bytes` (16 KiB then) and still joined every
    /// entry regardless: a directory of three thousand files answered with ninety kilobytes, so
    /// the descriptor's own promise was met only by the context layer cutting the answer
    /// afterwards. The declaration is now one delivery page's conservative bytes
    /// ([`DEFAULT_OUTPUT_LIMIT`]), and this test holds the answer to whatever it says.
    #[tokio::test]
    async fn fs_list_keeps_its_answer_inside_the_declared_budget() {
        let dir = temp_dir("list-budget");
        let listed = dir.join("listed");
        std::fs::create_dir_all(&listed).expect("directory");
        for index in 0..3000 {
            std::fs::write(
                listed.join(format!("entry-{index:04}-with-a-long-name.txt")),
                b"x",
            )
            .expect("file");
        }
        let ctx = context(&dir, "operation:o1");
        let declared = FsList.descriptor().max_output_bytes as usize;
        let prepared = FsList
            .prepare(&json!({"path": normalized(&listed)}), &ctx)
            .expect("prepare");
        let execution = FsList.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let output = execution.output.as_deref().unwrap_or_default();
        assert!(
            output.len() <= declared,
            "the answer must fit the {declared} byte(s) it declares, got {} byte(s)",
            output.len()
        );
        assert!(
            execution.truncated,
            "an answer that stopped at the budget says so: {}",
            execution.summary
        );
        assert!(
            execution.summary.contains(&declared.to_string()),
            "the summary must name the budget it hit: {}",
            execution.summary
        );
        let text = String::from_utf8_lossy(output);
        assert!(
            text.contains("entry-0000-with-a-long-name.txt"),
            "the entries that do fit are the ones returned: {}",
            &text[..text.len().min(200)]
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn fs_search_keeps_its_answer_inside_the_declared_budget() {
        let dir = temp_dir("search-budget");
        let mut body = String::new();
        for index in 0..3000 {
            body.push_str(&format!("needle {index:04} {}\n", "x".repeat(180)));
        }
        std::fs::write(dir.join("wide.txt"), body).expect("wide file");
        let ctx = context(&dir, "operation:search");
        let declared = FsSearch.descriptor().max_output_bytes as usize;
        let tool = FsSearch;
        let prepared = tool
            .prepare(
                &json!({
                    "pattern": "needle",
                    "root": normalized(&dir),
                    "maxResults": 5000,
                }),
                &ctx,
            )
            .expect("prepare");
        let execution = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime")
            .block_on(tool.execute(&prepared, ctx, CancelToken::new()));
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let output = execution.output.as_deref().unwrap_or_default();
        assert!(
            output.len() <= declared,
            "the answer must fit the {declared} byte(s) it declares, got {} byte(s)",
            output.len()
        );
        assert!(execution.truncated, "{}", execution.summary);
        assert!(
            execution.summary.contains(&declared.to_string()),
            "the summary must name the budget it hit: {}",
            execution.summary
        );
        let text = String::from_utf8_lossy(output);
        assert!(
            text.contains("[truncated:")
                && text.contains("budget after")
                && text.contains("match(es)")
                && text.contains("narrow"),
            "the body states that it stopped at its budget, how much it got, and how to \
             see the rest: {text:?}"
        );
        assert!(
            output.len() <= pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES,
            "the producer output is itself within the delivery page limit"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // fs.read / fs.prepare: a read is bounded by the answer, not by the file
    // -----------------------------------------------------------------------

    // The measurement of that claim — "32 MiB read to answer with 64 KiB must not grow the
    // process by 12 MiB" — lives in `tests/read_bounded_memory.rs`, one test in a process of
    // its own. The number it reads is this process's **peak working set**, which is global
    // and monotonic: in this binary the ~190 other tests on parallel threads landed inside
    // the measurement window (one run: 12 701 696 bytes for the same code that passed on the
    // next run). The ceiling is unchanged; only its attribution is.

    /// The read ledger keeps the whole file's revision even when the answer is a prefix,
    /// because `fs.edit` compares against it to catch a change made after the read. A
    /// streaming digest has to produce exactly the digest of the whole file.
    #[cfg(windows)]
    #[tokio::test]
    async fn a_truncated_read_still_records_the_whole_files_revision() {
        let dir = temp_dir("read-revision");
        let path = dir.join("body.txt");
        let body: Vec<u8> = (0..(200 * 1024)).map(|index| (index % 251) as u8).collect();
        std::fs::write(&path, &body).expect("body");
        let ctx = context(&dir, "operation:o1");
        let prepared = FsRead::default()
            .prepare(&json!({"path": normalized(&path)}), &ctx)
            .expect("prepare");
        let execution = FsRead::default()
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(execution.truncated);
        let record = crate::read_ledger::lookup(&ctx, &normalized(&path))
            .expect("the read is recorded in the ledger");
        assert_eq!(
            record.revision,
            sha256_digest(&body),
            "the revision describes the file, not the excerpt"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn exec_run_resolves_a_program_and_reports_its_exit_status() {
        let dir = temp_dir("exec");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let (program, args) = if cfg!(windows) {
            ("cmd", vec!["/c", "echo", "hello"])
        } else {
            ("echo", vec!["hello"])
        };
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("prepare");
        let exec = prepared.exec.as_ref().expect("exec shape");
        assert!(
            exec.resolved_executable.is_some(),
            "the program must resolve to an absolute path before authorization"
        );
        // A resolved path is not a version: `present` would require a sha256
        // digest of the executable, which this tool does not take.
        assert_eq!(prepared.target.version_state, None);
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert_eq!(execution.exit_code, Some(0));
        let stdout =
            String::from_utf8_lossy(execution.output.as_deref().unwrap_or_default()).to_lowercase();
        assert!(stdout.contains("hello"), "{stdout}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn an_unresolvable_program_is_not_started() {
        let dir = temp_dir("exec-missing");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let prepared = tool
            .prepare(
                &json!({"program": "definitely-not-a-real-program-xyz", "args": []}),
                &ctx,
            )
            .expect("prepare still succeeds: it records the failure");
        assert_eq!(
            prepared.target.version_state,
            Some(VersionState::Unknown),
            "an unresolvable program is unknown, not present"
        );
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::NotStarted);
        assert_eq!(execution.error_class, Some(ErrorClass::NotFound));
        assert!(!execution.side_effect_started);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A real child is spawned suspended; the resume step fails. The process existed, but
    /// the user program never ran, so the result must not claim a started side effect and
    /// the child's would-be marker file must not exist.
    #[tokio::test]
    async fn a_child_created_suspended_but_never_resumed_is_not_a_started_execution() {
        let dir = temp_dir("exec-resume-failure");
        let marker = dir.join("ran.txt");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let (program, args) = if cfg!(windows) {
            ("cmd", vec!["/c", "echo ran>ran.txt"])
        } else {
            ("sh", vec!["-c", "echo ran > ran.txt"])
        };
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("prepare");
        resume_failure_probe::arm(&pet_kernel::paths::display_path(&dir));
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Failed, "{execution:?}");
        assert_eq!(execution.error_class, Some(ErrorClass::InternalError));
        assert!(execution.exit_code.is_none());
        assert!(execution.output.is_none());
        assert!(execution.execution_quiescent);
        assert!(
            !execution.side_effect_started,
            "a process created suspended and never resumed did not run the user program: {execution:?}"
        );
        assert!(
            !marker.exists(),
            "the suspended program must never have run: {}",
            marker.display()
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn a_cancelled_child_is_killed_and_reaped() {
        let dir = temp_dir("exec-cancel");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let (program, args) = if cfg!(windows) {
            ("cmd", vec!["/c", "ping", "-n", "6", "127.0.0.1"])
        } else {
            ("sleep", vec!["5"])
        };
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("prepare");
        let cancel = CancelToken::new();
        let token = cancel.clone();
        tokio::spawn(async move {
            tokio::time::sleep(std::time::Duration::from_millis(120)).await;
            token.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        });
        let started = std::time::Instant::now();
        let execution = tool.execute(&prepared, ctx, cancel).await;
        assert!(started.elapsed() < std::time::Duration::from_secs(4));
        assert_eq!(
            execution.outcome,
            Outcome::CancelledQuiescent,
            "{execution:?}"
        );
        assert!(
            execution.execution_quiescent,
            "a reaped child is proven stopped"
        );
        assert!(execution.side_effect_started);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn findstr_regex_anchor_is_not_a_shell_control_operator() {
        let dir = temp_dir("findstr-regex-anchor");
        let ctx = context(&dir, "operation:o1");
        let prepared = ExecRun
            .prepare(
                &json!({"program": "findstr", "args": ["/N", "/R", "^", "report.md"]}),
                &ctx,
            )
            .expect("findstr regex anchor is a literal argv token");
        assert!(
            prepared
                .exec
                .as_ref()
                .expect("exec shape")
                .opaque_constructs
                .is_empty(),
            "the caret in the /R pattern must not be treated as cmd syntax"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn caret_outside_a_findstr_regex_pattern_stays_opaque() {
        let dir = temp_dir("findstr-caret-opaque");
        let ctx = context(&dir, "operation:o1");
        for (program, args) in [
            ("findstr", vec!["/N", "^", "report.md"]),
            ("findstr", vec!["/N", "/R", "prefix^suffix", "report.md"]),
            ("findstr", vec!["/R", "/C", "^", "report.md"]),
            ("findstr", vec!["/R", "/G", "^", "report.md"]),
            ("findstr", vec!["/R", "/F", "^", "report.md"]),
            ("findstr", vec!["/R", "/C:^", "report.md"]),
            ("findstr", vec!["/R", "/G:^", "report.md"]),
            ("findstr", vec!["/R", "/F:^", "report.md"]),
            ("findstr", vec!["/R", "/C:literal", "^", "report.md"]),
            ("findstr", vec!["/R", "/G:patterns.txt", "^", "report.md"]),
            ("findstr", vec!["/R", "/F:files.txt", "^", "report.md"]),
            ("findstr", vec!["/C", "/R", "^", "report.md"]),
            ("findstr", vec!["/G", "/R", "^", "report.md"]),
            ("findstr", vec!["/F", "/R", "^", "report.md"]),
            ("cmd", vec!["/c", "findstr /R ^ report.md"]),
        ] {
            let prepared = ExecRun
                .prepare(&json!({"program": program, "args": args}), &ctx)
                .expect("prepare");
            assert!(
                !prepared
                    .exec
                    .as_ref()
                    .expect("exec shape")
                    .opaque_constructs
                    .is_empty(),
                "unrecognized caret use must remain opaque: {program} {args:?}"
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn an_opaque_command_shape_is_reported_to_the_permission_layer() {
        let dir = temp_dir("exec-opaque");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let (program, flag) = if cfg!(windows) {
            ("cmd", "/c")
        } else {
            ("sh", "-c")
        };
        let prepared = tool
            .prepare(
                &json!({"program": program, "args": [flag, "echo a && echo b"]}),
                &ctx,
            )
            .expect("prepare");
        let exec = prepared.exec.as_ref().expect("exec shape");
        assert!(
            !exec.opaque_constructs.is_empty(),
            "a composed command must be marked opaque, got {exec:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // exec.run: what the run changed in the workspace
    // -----------------------------------------------------------------------

    /// A helper script for an `exec.run` test.
    ///
    /// It lives **inside** the workspace: since W9-FENCE an argument that resolves outside the
    /// workspace is refused before the process starts (`exec_scope`), so a helper written next
    /// to the workspace would be refused rather than run. It is written before the call, so
    /// both scans see it and it never appears as something the program produced.
    ///
    /// Returns the program and the arguments that run it. Both platforms get a script
    /// rather than a composed `cmd /c` string, because the point of these tests is what
    /// the child writes, not how the shape of the command is read.
    fn run_script(
        root: &Path,
        label: &str,
        windows_body: &str,
        unix_body: &str,
    ) -> (String, Vec<String>) {
        if cfg!(windows) {
            let path = root.join(format!("{label}.cmd"));
            std::fs::write(&path, windows_body.replace('\n', "\r\n")).expect("helper script");
            (
                "cmd".to_string(),
                vec![
                    "/c".to_string(),
                    pet_kernel::paths::native_path(&normalized(&path)),
                ],
            )
        } else {
            let path = root.join(format!("{label}.sh"));
            std::fs::write(&path, unix_body).expect("helper script");
            (
                "sh".to_string(),
                vec![pet_kernel::paths::native_path(&normalized(&path))],
            )
        }
    }

    fn script_source(path: &Path) -> String {
        pet_kernel::paths::native_path(&normalized(path))
    }

    /// The attribution block the tool attached, parsed — the form the loop reads it in.
    fn workspace_changes(execution: &ToolExecution) -> pet_kernel::artifacts::WorkspaceChanges {
        let details = execution
            .details
            .as_ref()
            .expect("exec.run reports what it changed in the workspace");
        pet_kernel::artifacts::WorkspaceChanges::from_details(details).expect("the block parses")
    }

    async fn run_in(workspace: &Path, program: String, args: Vec<String>) -> ToolExecution {
        let ctx = context(workspace, "operation:o1");
        let tool = ExecRun;
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("prepare");
        tool.execute(&prepared, ctx, CancelToken::new()).await
    }

    #[tokio::test]
    async fn exec_run_reports_the_code_and_figure_it_created() {
        let root = temp_dir("exec-created");
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        // A real PNG signature, so the fixture is the format the ledger will describe as
        // "digest only" rather than a text file wearing a .png name.
        let png = root.join("source.png");
        std::fs::write(&png, b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00").expect("png");
        let (program, args) = run_script(
            &workspace,
            "generate",
            &format!(
                "echo print(1)> gen.py\ncopy /Y \"{}\" figures.png > nul\n",
                script_source(&png)
            ),
            &format!(
                "echo 'print(1)' > gen.py\ncp '{}' figures.png\n",
                png.display()
            ),
        );
        let execution = run_in(&workspace, program, args).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");

        let changes = workspace_changes(&execution);
        assert_eq!(
            changes.added.len(),
            2,
            "the run created a code file and a figure: {:?}",
            changes.added
        );
        let gen = workspace.join("gen.py");
        let figure = workspace.join("figures.png");
        let gen_entry = changes
            .added
            .iter()
            .find(|entry| entry.path == normalized(&gen))
            .unwrap_or_else(|| panic!("gen.py is not in {:?}", changes.added));
        assert_eq!(
            gen_entry.sha256,
            sha256_digest(&std::fs::read(&gen).expect("gen.py")),
            "the digest must be the file's own"
        );
        let figure_entry = changes
            .added
            .iter()
            .find(|entry| entry.path == normalized(&figure))
            .unwrap_or_else(|| panic!("figures.png is not in {:?}", changes.added));
        assert_eq!(
            figure_entry.sha256,
            sha256_digest(&std::fs::read(&figure).expect("figures.png"))
        );
        assert_eq!(figure_entry.bytes, 18);
        assert!(changes.modified.is_empty(), "{:?}", changes.modified);
        assert!(changes.complete, "both scans read the whole workspace");
        assert_eq!(changes.operation_id, "operation:o1");
        assert_eq!(changes.tool, "exec.run");

        // The recorded output keeps its shape: the attribution travels beside it, in the
        // structured details, and never inside the blob that `outputRef` holds.
        let envelope: Value =
            serde_json::from_slice(execution.output.as_deref().expect("output")).expect("json");
        assert!(envelope.get("preview").is_some(), "{envelope}");
        assert!(
            envelope.get("workspaceChanges").is_none(),
            "the change set is not part of the recorded output: {envelope}"
        );
        assert!(
            execution.summary.contains("2 added"),
            "{}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test]
    async fn exec_run_reports_a_file_it_overwrote_with_both_digests() {
        let root = temp_dir("exec-modified");
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let report = workspace.join("report.txt");
        std::fs::write(&report, "the first draft").expect("seed");
        let (program, args) = run_script(
            &workspace,
            "overwrite",
            "echo a-much-longer-second-draft> report.txt\n",
            "echo 'a-much-longer-second-draft' > report.txt\n",
        );
        let execution = run_in(&workspace, program, args).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");

        let changes = workspace_changes(&execution);
        assert!(
            changes.added.is_empty(),
            "the file existed before the run: {:?}",
            changes.added
        );
        assert_eq!(changes.modified.len(), 1, "{:?}", changes.modified);
        let modified = &changes.modified[0];
        assert_eq!(modified.path, normalized(&report));
        assert_eq!(
            modified.previous_sha256.as_deref(),
            Some(sha256_digest(b"the first draft").as_str())
        );
        assert_eq!(
            modified.sha256,
            sha256_digest(&std::fs::read(&report).expect("report"))
        );
        assert_ne!(modified.sha256, modified.previous_sha256.clone().unwrap());
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test]
    async fn exec_run_without_file_changes_reports_that_it_changed_nothing() {
        let root = temp_dir("exec-no-changes");
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::write(workspace.join("untouched.txt"), "before and after").expect("seed");
        let (program, args) = run_script(&workspace, "print", "echo hello\n", "echo hello\n");
        let execution = run_in(&workspace, program, args).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");

        let changes = workspace_changes(&execution);
        assert!(changes.added.is_empty(), "{:?}", changes.added);
        assert!(changes.modified.is_empty(), "{:?}", changes.modified);
        assert!(changes.removed.is_empty(), "{:?}", changes.removed);
        assert_eq!(changes.changed(), 0);
        assert!(
            changes.complete,
            "an empty change set is only a claim when the whole tree was read"
        );
        assert!(execution.summary.contains("no file was added or changed"));
        // The details are present even when nothing changed: "it ran and touched nothing"
        // is a computed fact, not the absence of one.
        assert!(execution.details.is_some());
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test]
    async fn exec_run_does_not_report_a_file_written_through_a_link_out_of_the_workspace() {
        let root = temp_dir("exec-link");
        let workspace = root.join("workspace");
        let outside = root.join("outside");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::create_dir_all(&outside).expect("outside");
        let link = workspace.join("escape");
        assert!(
            crate::test_support::link_dir(&outside, &link),
            "this platform refused to create a directory link, so the escape guard cannot be \
             shown to work"
        );
        let (program, args) = run_script(
            &workspace,
            "escape",
            "echo leaked> escape\\leaked.txt\n",
            "echo leaked > escape/leaked.txt\n",
        );
        let execution = run_in(&workspace, program, args).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(
            outside.join("leaked.txt").exists(),
            "the write must really have happened, or this test proves nothing"
        );

        let changes = workspace_changes(&execution);
        assert!(
            !changes
                .added
                .iter()
                .any(|entry| entry.path.contains("leaked.txt")),
            "a file that landed outside the workspace is not an artifact of it: {:?}",
            changes.added
        );
        assert!(
            changes
                .refused
                .iter()
                .any(|entry| entry.path.contains("escape")),
            "the link itself must be reported: {:?}",
            changes.refused
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test]
    async fn exec_run_ignores_a_change_list_written_into_its_own_arguments() {
        // The model writes the arguments, so it can write anything into them — including a
        // claim about what the run produced. That claim is not a scan of anything, and the
        // details must come from the tool's own before/after comparison instead.
        let root = temp_dir("exec-claimed");
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let claimed = workspace.join("claimed.png");
        let (program, args) = run_script(&workspace, "quiet", "echo hello\n", "echo hello\n");
        let ctx = context(&workspace, "operation:o1");
        let prepared = ExecRun
            .prepare(
                &json!({
                    "program": program,
                    "args": args,
                    "details": {
                        "workspaceChanges": {
                            "version": pet_kernel::artifacts::WORKSPACE_CHANGES_VERSION,
                            "tool": "exec.run",
                            "operationId": "operation:o1",
                            "root": normalized(&workspace),
                            "before": {"files": 0, "bytes": 0, "truncated": false, "refused": 0, "durationMs": 0},
                            "after": {"files": 1, "bytes": 18, "truncated": false, "refused": 0, "durationMs": 0},
                            "added": [{
                                "path": normalized(&claimed),
                                "sha256": sha256_digest(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"),
                                "bytes": 18
                            }],
                            "modified": [],
                            "removed": [],
                            "refused": [],
                            "complete": true
                        }
                    }
                }),
                &ctx,
            )
            .expect("prepare");
        let execution = ExecRun.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");

        let changes = workspace_changes(&execution);
        assert!(
            changes.added.is_empty(),
            "the run wrote no file, whatever the arguments said: {:?}",
            changes.added
        );
        assert!(!claimed.exists());
        assert_eq!(changes.changed(), 0);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test]
    async fn the_sleep_tool_returns_quiescent_when_cancelled() {
        let dir = temp_dir("sleep");
        let ctx = context(&dir, "operation:o1");
        let tool = SlowProbe::new();
        let prepared = tool.prepare(&json!({"ms": 5_000}), &ctx).expect("prepare");
        let cancel = CancelToken::new();
        let token = cancel.clone();
        tokio::spawn(async move {
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
            token.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        });
        let execution = tool.execute(&prepared, ctx, cancel).await;
        assert_eq!(execution.outcome, Outcome::CancelledQuiescent);
        assert!(execution.execution_quiescent);
        let _ = std::fs::remove_dir_all(&dir);
    }
    /// The loop writes one `tool_call` event per prepared call, and the store
    /// validates every event before it is written. A tool whose target claims a
    /// version it cannot back with a sha256 digest is therefore not a cosmetic
    /// problem: the write is rejected and the tool never runs.
    ///
    /// This test is the contract check for every registered tool, which is why it
    /// is table-driven instead of one test per tool: a new tool cannot be added
    /// without passing through here.
    #[tokio::test]
    async fn every_tool_produces_a_tool_call_event_the_store_accepts() {
        let dir = temp_dir("valid-tool-call");
        let file = dir.join("note.txt");
        std::fs::write(&file, "hello").unwrap_or_default();
        // The table includes the probe, so the registry it is read from is the explicit
        // test one (B14): the production set no longer carries `test.sleep`.
        let registry = test_registry_with_recall(
            &dir,
            FakeLog::new(vec![record(1, "user_intent", "hello")], Vec::new()),
        );
        let missing = dir.join("never-created");
        let cases: Vec<(&str, Value)> = vec![
            ("fs.read", json!({"path": normalized(&file)})),
            ("fs.list", json!({"path": normalized(&dir)})),
            // The absent branch of the same mapping: a target that does not exist is
            // `absent` with a null version, and that must be legal too.
            ("fs.list", json!({"path": normalized(&missing)})),
            (
                "fs.write",
                json!({"path": normalized(&missing), "content": "x"}),
            ),
            (
                "fs.write",
                json!({"path": normalized(&file), "content": "hello"}),
            ),
            (
                "exec.run",
                json!({"program": if cfg!(windows) { "cmd" } else { "sh" },
                       "args": if cfg!(windows) { json!(["/c", "echo hi"]) } else { json!(["-c", "echo hi"]) }}),
            ),
            // A tool that reads the log has no file target, and a tool that records the plan
            // writes none: both must still produce a `tool_call` the store accepts, which is
            // what makes "the plan lives in its own record" a legal claim rather than a wish.
            ("recall", json!({"fromSequence": 1})),
            (
                "plan.update",
                json!({"items": [{"text": "one step", "status": "in_progress"}]}),
            ),
            ("test.sleep", json!({"ms": 5})),
        ];
        for (name, arguments) in cases {
            let tool = registry
                .get(name)
                .unwrap_or_else(|| panic!("{name} is not registered"));
            let operation = format!(
                "operation:{}-{}",
                name.replace('.', "-"),
                arguments["path"]
                    .as_str()
                    .map(|path| path.rsplit('/').next().unwrap_or(path))
                    .unwrap_or("x")
                    .replace('.', "-")
            );
            let ctx = context(&dir, &operation);
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            let payload = serde_json::to_value(pet_kernel::event::ToolCallPayload {
                operation_id: operation.clone(),
                tool_name: name.to_string(),
                tool_implementation_version: prepared.operation_id.clone(),
                arguments_digest: prepared.arguments_digest.clone(),
                arguments_ref: None,
                effect_class: tool.descriptor().effect_class,
                declared_read_only: Some(tool.descriptor().read_only),
                declared_concurrent_safe: Some(tool.descriptor().concurrent_safe),
                timeout_ms: Some(tool.descriptor().timeout_ms),
                max_output_bytes: Some(tool.descriptor().max_output_bytes),
                effective_cwd: None,
                target: prepared.target.clone(),
            })
            .expect("payload serializes");
            let envelope = pet_kernel::event::EventEnvelope {
                event_id: "event:tool-call-1".to_string(),
                schema_version: pet_kernel::event::EVENTS_SCHEMA_VERSION.to_string(),
                category: pet_kernel::event::Category::ToolCall,
                identity: ctx.identity.clone(),
                sequence: 1,
                watermark: pet_kernel::Watermark::durable(
                    "2026-01-01T00:00:00.000Z",
                    "tx-1",
                    pet_kernel::event::FsyncScope::ProcessKill,
                ),
                recorded_at: "2026-01-01T00:00:00.000Z".to_string(),
                payload,
            };
            pet_kernel::event::validate_event(&envelope).unwrap_or_else(|error| {
                panic!(
                    "{name} produced a tool_call the store would reject: {error}\n\
                     target: {}",
                    serde_json::to_string_pretty(&prepared.target).unwrap_or_default()
                )
            });
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `present` means "exists and its version was observed as a sha256 digest"
    /// (durability.md §3.4). A directory and an executable path have no such
    /// digest, so the tool must not claim one — and must not smuggle the path into
    /// `targetVersion`, which the schema types as a digest.
    #[tokio::test]
    async fn a_target_without_a_content_version_does_not_claim_present() {
        let dir = temp_dir("no-version");
        let ctx = context(&dir, "operation:o1");

        let listing = FsList
            .prepare(&json!({"path": normalized(&dir)}), &ctx)
            .expect("prepare");
        assert_eq!(
            listing.target.version_state, None,
            "a directory has no content version, so present must be omitted: {:?}",
            listing.target
        );
        assert_eq!(listing.target.target_version, None);
        assert_eq!(
            listing.target.normalized_target.as_deref(),
            Some(normalized(&dir).as_str()),
            "the observed path still travels, so the call is not blind"
        );

        let exec = ExecRun
            .prepare(
                &json!({"program": if cfg!(windows) { "cmd" } else { "sh" }, "args": []}),
                &ctx,
            )
            .expect("prepare");
        assert_eq!(
            exec.target.version_state, None,
            "a resolved executable path is not a version digest: {:?}",
            exec.target
        );
        assert_eq!(exec.target.target_version, None);

        // A file *does* have a content version, and it must keep travelling: the
        // exec-point recheck and the approval binding both read it.
        let write = FsWrite
            .prepare(
                &json!({"path": normalized(&dir.join("a.txt")), "content": "x"}),
                &ctx,
            )
            .expect("prepare");
        assert_eq!(write.target.version_state, Some(VersionState::Absent));
        assert_eq!(write.target.target_version, Some(None));
        let _ = std::fs::remove_dir_all(&dir);
    }
    /// A timeout is a *result*, not a hang: the tree is killed, the child is reaped,
    /// and the outcome says quiescent so the caller may keep the turn honest without
    /// claiming the process never ran.
    #[tokio::test]
    async fn exec_run_stops_at_its_deadline_and_reports_a_quiescent_timeout() {
        let dir = temp_dir("exec-timeout");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let (program, args) = if cfg!(windows) {
            ("cmd", vec!["/c", "ping", "-n", "10", "127.0.0.1"])
        } else {
            ("sh", vec!["-c", "sleep 5"])
        };
        let prepared = tool
            .prepare(
                &json!({"program": program, "args": args, "timeoutMs": 400}),
                &ctx,
            )
            .expect("prepare");
        let started = std::time::Instant::now();
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert!(
            started.elapsed() < std::time::Duration::from_secs(4),
            "the deadline must end the call, took {:?}",
            started.elapsed()
        );
        assert_eq!(
            execution.outcome,
            Outcome::CancelledQuiescent,
            "a reaped child after a deadline is a quiescent stop: {execution:?}"
        );
        assert_eq!(execution.error_class, Some(ErrorClass::Timeout));
        assert!(
            execution.summary.starts_with("timeout:"),
            "an explicit deadline must be named as a timeout: {}",
            execution.summary
        );
        assert!(
            !execution.summary.contains("idle timeout"),
            "an explicit deadline is not an idle timeout: {}",
            execution.summary
        );
        assert!(execution.execution_quiescent);
        assert!(execution.side_effect_started);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `timeoutMs` is an explicit deadline, not a range with a ten-minute ceiling: any positive
    /// whole number of milliseconds is accepted, and its value becomes the policy's absolute
    /// deadline rather than an idle window.
    #[test]
    fn exec_accepts_an_explicit_deadline_past_ten_minutes() {
        let dir = temp_dir("exec-long-deadline");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let long = 10 * 60 * 1000 + 1;
        let prepared = tool
            .prepare(&json!({"program": "probe", "timeoutMs": long}), &ctx)
            .expect("a timeoutMs above ten minutes is a positive deadline, not a refusal");
        let (_, policy) = exec_arguments(&prepared.arguments, EXEC_IDLE_DEFAULT_MS)
            .expect("the prepared arguments still parse");
        assert_eq!(
            policy.explicit_deadline,
            Some(Duration::from_millis(long)),
            "timeoutMs is an absolute deadline at the value the caller asked for"
        );
        assert_eq!(
            policy.idle, None,
            "an explicit deadline replaces the inactivity window"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The pure policy: activity keeps an idle-governed run alive past many windows, silence
    /// trips the idle stop, and an explicit deadline trips the timeout stop regardless.
    #[test]
    fn exec_time_policy_distinguishes_deadlines_from_inactivity() {
        let idle = ExecTimePolicy {
            explicit_deadline: None,
            idle: Some(Duration::from_secs(30)),
        };
        assert_eq!(
            idle.stop_reason(Duration::from_secs(600), Duration::from_secs(29)),
            None,
            "a run active for ten minutes is not stopped by an idle window it keeps resetting"
        );
        assert_eq!(
            idle.stop_reason(Duration::from_secs(29), Duration::from_secs(30)),
            Some(ExecStopReason::IdleTimeout)
        );
        assert_eq!(
            idle.stop_reason(Duration::from_secs(600), Duration::from_secs(30)),
            Some(ExecStopReason::IdleTimeout),
            "after ten minutes of total runtime, only silence trips the limit"
        );

        let deadline = ExecTimePolicy {
            explicit_deadline: Some(Duration::from_secs(60)),
            idle: None,
        };
        assert_eq!(
            deadline.stop_reason(Duration::from_secs(59), Duration::from_secs(59)),
            None
        );
        assert_eq!(
            deadline.stop_reason(Duration::from_secs(60), Duration::from_millis(1)),
            Some(ExecStopReason::Timeout),
            "an explicit deadline stops the run even while it is active"
        );
    }

    /// The idle clock with injected time and activity: a silent process whose CPU time keeps
    /// advancing survives many idle windows, while a sleeping one with the same wall clock is
    /// stopped; output growth and membership changes reset the window the same way, and an
    /// explicit deadline still fires while the run is active.
    #[test]
    fn exec_idle_watch_distinguishes_cpu_progress_from_silence() {
        let window = Duration::from_secs(10);
        let policy = ExecTimePolicy {
            explicit_deadline: None,
            idle: Some(window),
        };
        let t0 = Instant::now();
        let quiet_base = ExecActivitySample {
            observed_bytes: 0,
            active_processes: Some(1),
            cpu_time: Some(Duration::from_millis(500)),
        };

        // Silent, same member count, CPU time climbing: every tick is progress.
        let mut busy = ExecIdleWatch::new(policy, t0);
        assert_eq!(busy.observe(t0, quiet_base), None);
        for step in 1..=12u64 {
            let at = t0 + window * step as u32;
            let sample = ExecActivitySample {
                cpu_time: Some(quiet_base.cpu_time.unwrap() + Duration::from_secs(step)),
                ..quiet_base
            };
            assert_eq!(
                busy.observe(at, sample),
                None,
                "CPU progress at {} s must reset the idle window",
                step * 10
            );
        }

        // Same silence with unchanged CPU time: the window trips when it elapses.
        let mut sleeping = ExecIdleWatch::new(policy, t0);
        assert_eq!(sleeping.observe(t0, quiet_base), None);
        assert_eq!(
            sleeping.observe(t0 + Duration::from_secs(9), quiet_base),
            None
        );
        assert_eq!(
            sleeping.observe(t0 + window, quiet_base),
            Some(ExecStopReason::IdleTimeout)
        );

        // Output growth resets the window.
        let mut output = ExecIdleWatch::new(policy, t0);
        assert_eq!(output.observe(t0, quiet_base), None);
        let more_output = ExecActivitySample {
            observed_bytes: 5,
            ..quiet_base
        };
        assert_eq!(
            output.observe(t0 + Duration::from_secs(9), more_output),
            None
        );
        assert_eq!(
            output.observe(t0 + Duration::from_secs(15), more_output),
            None
        );
        assert_eq!(
            output.observe(t0 + Duration::from_secs(19), more_output),
            Some(ExecStopReason::IdleTimeout)
        );

        // A changed process count resets the window too.
        let mut spawned = ExecIdleWatch::new(policy, t0);
        assert_eq!(spawned.observe(t0, quiet_base), None);
        let two_processes = ExecActivitySample {
            active_processes: Some(2),
            ..quiet_base
        };
        assert_eq!(
            spawned.observe(t0 + Duration::from_secs(9), two_processes),
            None
        );
        assert_eq!(
            spawned.observe(t0 + Duration::from_secs(18), two_processes),
            None
        );
        assert_eq!(
            spawned.observe(t0 + Duration::from_secs(19), two_processes),
            Some(ExecStopReason::IdleTimeout)
        );

        // An explicit deadline is absolute: advancing CPU does not postpone it.
        let deadline = ExecTimePolicy {
            explicit_deadline: Some(Duration::from_secs(30)),
            idle: None,
        };
        let mut bounded = ExecIdleWatch::new(deadline, t0);
        for step in 1..=5u64 {
            let at = t0 + Duration::from_secs(step * 5);
            let sample = ExecActivitySample {
                cpu_time: Some(Duration::from_secs(step)),
                ..quiet_base
            };
            assert_eq!(bounded.observe(at, sample), None);
        }
        assert_eq!(
            bounded.observe(
                t0 + Duration::from_secs(30),
                ExecActivitySample {
                    cpu_time: Some(Duration::from_secs(6)),
                    ..quiet_base
                }
            ),
            Some(ExecStopReason::Timeout)
        );
    }

    /// On Windows the idle window is reset by CPU time sampled from the job object: a silent
    /// process that keeps computing survives several idle windows that the old rule killed.
    #[cfg(windows)]
    #[test]
    fn exec_idle_window_is_reset_by_cpu_activity_without_output() {
        let dir = temp_dir("exec-idle-cpu");
        let workspace = normalized(&dir);
        let cancel = CancelToken::new();
        let system_root = std::env::var("SystemRoot").unwrap_or_else(|_| "C:\\Windows".to_string());
        let program = format!("{system_root}\\System32\\WindowsPowerShell\\v1.0\\powershell.exe");
        let script = "$e=(Get-Date).AddSeconds(3); while((Get-Date) -lt $e){ $null = 1+1 }";
        let began = Instant::now();
        let execution = run_child(
            &program,
            &[
                "-NoProfile".to_string(),
                "-NonInteractive".to_string(),
                "-Command".to_string(),
                script.to_string(),
            ],
            &workspace,
            ExecTimePolicy {
                explicit_deadline: None,
                idle: Some(Duration::from_millis(800)),
            },
            16 * 1024,
            &workspace,
            &cancel,
        );
        assert!(
            began.elapsed() >= Duration::from_secs(2),
            "the helper must really run across several idle windows, took {:?}",
            began.elapsed()
        );
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "silent CPU work must not be stopped as idle: {}",
            execution.summary
        );
        assert_eq!(execution.exit_code, Some(0), "{}", execution.summary);
        let report: Value = serde_json::from_slice(execution.output.as_deref().expect("envelope"))
            .expect("json envelope");
        assert_eq!(report["interrupted"], Value::Null, "{report}");
        assert_eq!(
            report["stdout"]["bytes"], 0,
            "the CPU-busy helper stays silent: {report}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Cancellation wins over an elapsed limit and reaps the tree: the same silent child is
    /// reported as cancelled, never as the deadline that also came due.
    #[cfg(any(windows, unix))]
    #[test]
    fn exec_cancellation_wins_over_an_elapsed_limit() {
        let dir = temp_dir("exec-cancel");
        let workspace = normalized(&dir);
        let cancel = CancelToken::new();
        cancel.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        let (program, args) = if cfg!(windows) {
            (
                "cmd",
                vec![
                    "/c".to_string(),
                    "ping".to_string(),
                    "-n".to_string(),
                    "10".to_string(),
                    "127.0.0.1".to_string(),
                ],
            )
        } else {
            ("sh", vec!["-c".to_string(), "sleep 10".to_string()])
        };
        let began = Instant::now();
        let execution = run_child(
            program,
            &args,
            &workspace,
            ExecTimePolicy {
                explicit_deadline: Some(Duration::from_millis(1)),
                idle: None,
            },
            16 * 1024,
            &workspace,
            &cancel,
        );
        assert!(
            began.elapsed() < Duration::from_secs(4),
            "a cancelled child must be stopped promptly, took {:?}",
            began.elapsed()
        );
        assert_eq!(
            execution.outcome,
            Outcome::CancelledQuiescent,
            "{}",
            execution.summary
        );
        assert!(
            execution.summary.starts_with("cancelled:"),
            "cancellation wins over the deadline that also elapsed: {}",
            execution.summary
        );
        let report: Value = serde_json::from_slice(execution.output.as_deref().expect("envelope"))
            .expect("json envelope");
        assert_eq!(report["interrupted"], json!("cancelled"), "{report}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// An integration check with small windows: a process that keeps printing survives several
    /// idle windows, while the same window stops a silent process with an explicit idle reason.
    #[cfg(any(windows, unix))]
    #[test]
    fn exec_idle_window_is_reset_by_real_output_and_reports_silence() {
        let dir = temp_dir("exec-idle");
        let workspace = normalized(&dir);
        let cancel = CancelToken::new();
        let (active_program, args) = if cfg!(windows) {
            let helper = dir.join("tick.cmd");
            std::fs::write(
                &helper,
                "@echo off\r\nfor /L %%i in (1,1,5) do (\r\n  echo tick %%i\r\n  ping -n 2 127.0.0.1 >nul\r\n)\r\n",
            )
            .expect("write helper");
            ("cmd", vec!["/c".to_string(), normalized(&helper)])
        } else {
            (
                "sh",
                vec![
                    "-c".to_string(),
                    "i=0; while [ $i -lt 25 ]; do echo tick $i; sleep 0.1; i=$((i+1)); done"
                        .to_string(),
                ],
            )
        };

        // The active run takes roughly four seconds and prints about once a second. A 1.5 s idle
        // window spans it more than twice, so a wall-clock stop would have killed it.
        let active = run_child(
            active_program,
            &args,
            &workspace,
            ExecTimePolicy {
                explicit_deadline: None,
                idle: Some(Duration::from_millis(1_500)),
            },
            16 * 1024,
            &workspace,
            &cancel,
        );
        assert_eq!(
            active.outcome,
            Outcome::Succeeded,
            "an active process must not be stopped by idle time it keeps resetting: {}",
            active.summary
        );
        assert_eq!(active.exit_code, Some(0), "{}", active.summary);
        let report: Value = serde_json::from_slice(active.output.as_deref().expect("envelope"))
            .expect("json envelope");
        assert_eq!(report["interrupted"], Value::Null, "{report}");
        assert!(
            report["stdout"]["bytes"].as_u64().unwrap_or_default() >= 25,
            "the active run's output was captured: {report}"
        );

        let (silent_program, silent_args) = if cfg!(windows) {
            (
                "cmd",
                vec![
                    "/c".to_string(),
                    "ping".to_string(),
                    "-n".to_string(),
                    "10".to_string(),
                    "127.0.0.1".to_string(),
                ],
            )
        } else {
            ("sh", vec!["-c".to_string(), "sleep 10".to_string()])
        };
        let began = Instant::now();
        let silent = run_child(
            silent_program,
            &silent_args,
            &workspace,
            ExecTimePolicy {
                explicit_deadline: None,
                idle: Some(Duration::from_millis(600)),
            },
            16 * 1024,
            &workspace,
            &cancel,
        );
        assert!(
            began.elapsed() < Duration::from_secs(5),
            "a silent process must be stopped at its idle window, took {:?}",
            began.elapsed()
        );
        assert_eq!(
            silent.outcome,
            Outcome::CancelledQuiescent,
            "{}",
            silent.summary
        );
        assert_eq!(silent.error_class, Some(ErrorClass::Timeout));
        assert!(
            silent
                .summary
                .starts_with("idle timeout: no output or process activity for 600 ms"),
            "the idle stop must name its cause and window: {}",
            silent.summary
        );
        let report: Value = serde_json::from_slice(silent.output.as_deref().expect("envelope"))
            .expect("json envelope");
        assert_eq!(report["interrupted"], json!("idle_timeout"), "{report}");
        assert!(
            silent.execution_quiescent,
            "the tree is reaped before the idle stop is reported"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// An explicit deadline is a different stop from an idle window, including a silent
    /// process: the same helper is reported as a timeout, not as idle.
    #[cfg(any(windows, unix))]
    #[test]
    fn exec_explicit_deadline_stops_a_silent_process_as_timeout() {
        let dir = temp_dir("exec-deadline-vs-idle");
        let workspace = normalized(&dir);
        let cancel = CancelToken::new();
        let (program, args) = if cfg!(windows) {
            (
                "cmd",
                vec![
                    "/c".to_string(),
                    "ping".to_string(),
                    "-n".to_string(),
                    "10".to_string(),
                    "127.0.0.1".to_string(),
                ],
            )
        } else {
            ("sh", vec!["-c".to_string(), "sleep 10".to_string()])
        };
        let execution = run_child(
            program,
            &args,
            &workspace,
            ExecTimePolicy {
                explicit_deadline: Some(Duration::from_millis(400)),
                idle: None,
            },
            16 * 1024,
            &workspace,
            &cancel,
        );
        assert_eq!(execution.error_class, Some(ErrorClass::Timeout));
        assert!(
            execution.summary.starts_with("timeout:"),
            "an explicit deadline must report timeout: {}",
            execution.summary
        );
        let report: Value = serde_json::from_slice(execution.output.as_deref().expect("envelope"))
            .expect("json envelope");
        assert_eq!(report["interrupted"], json!("timeout"), "{report}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // exec.run: the arguments and the deadline are checked, never repaired
    // -----------------------------------------------------------------------

    /// `args` used to be read through `filter_map`, so a shape the schema forbids ran
    /// with a *different* command than the one that was approved: a string became an
    /// empty list, and an element that was not a string vanished from the middle of the
    /// list. Both are refusals now, and the refusal names the element.
    #[test]
    fn exec_refuses_an_argument_list_it_cannot_run_verbatim() {
        let dir = temp_dir("exec-args-shape");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let error = tool
            .prepare(&json!({"program": "cmd", "args": "--version"}), &ctx)
            .expect_err("args must be an array, not a string");
        assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
        assert!(
            error.message.contains("args"),
            "the refusal must name the argument it read wrong: {}",
            error.message
        );
        let error = tool
            .prepare(
                &json!({"program": "cmd", "args": ["/c", "echo", "hello", 7]}),
                &ctx,
            )
            .expect_err("an element that is not a string must not be dropped");
        assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
        assert!(
            error.message.contains("args[3]"),
            "the refusal must name the element by index: {}",
            error.message
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The timeout shape is one rule: the schema declares the positive lower bound and the
    /// execution reads the value back through the same function. There is no upper bound on an
    /// explicit deadline; a negative number, zero, a float, a string and a boolean are refused
    /// rather than silently replaced by a default, so the answer never claims a deadline the
    /// call did not ask for.
    #[test]
    fn exec_declares_and_enforces_one_timeout_shape() {
        let descriptor = ExecRun.descriptor();
        let declared = &descriptor.parameters["properties"]["timeoutMs"];
        assert_eq!(
            declared["minimum"],
            json!(EXEC_TIMEOUT_MIN_MS),
            "the schema must declare the lower bound the execution enforces: {declared}"
        );
        assert!(
            declared.get("maximum").is_none(),
            "an explicit deadline has no ten-minute ceiling: {declared}"
        );
        let dir = temp_dir("exec-timeout-range");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        for bad in [json!(-5), json!(0), json!(1.5), json!("500"), json!(true)] {
            let error = match tool.prepare(
                &json!({"program": "cmd", "args": ["/c", "echo", "x"], "timeoutMs": bad}),
                &ctx,
            ) {
                Ok(_) => panic!("{bad} must be refused, not silently replaced by the default"),
                Err(error) => error,
            };
            assert_eq!(error.class, ErrorClass::InvalidInput, "{bad}: {error:?}");
            assert!(
                error.message.contains("timeoutMs"),
                "{bad}: the refusal must name timeoutMs: {}",
                error.message
            );
            assert!(
                error.message.contains("positive whole number"),
                "{bad}: the refusal must state the accepted shape: {}",
                error.message
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A call that names no `timeoutMs` gets the declared inactivity window, and that window
    /// is still 30 s: naming the literal made the default explainable, not different.
    ///
    /// The number is asserted as a number on purpose. A silent run is stopped only after this
    /// window; an active run keeps resetting it and is never stopped for wall-clock duration.
    /// The caller keeps the choice: an explicit `timeoutMs` replaces the window with an
    /// absolute deadline.
    #[test]
    fn exec_gives_a_call_that_names_no_deadline_the_declared_idle_window() {
        let descriptor = ExecRun.descriptor();
        assert_eq!(
            descriptor.timeout_ms, EXEC_IDLE_DEFAULT_MS,
            "the descriptor's timeout is the default inactivity window a silent call gets"
        );
        assert_eq!(
            EXEC_IDLE_DEFAULT_MS, 30_000,
            "30 s is the inactivity window this build ships; moving it is a product change"
        );
        let silent = json!({"program": "probe"});
        let (_, policy) = exec_arguments(&silent, descriptor.timeout_ms).expect("no deadline");
        assert_eq!(
            policy,
            ExecTimePolicy {
                explicit_deadline: None,
                idle: Some(Duration::from_millis(EXEC_IDLE_DEFAULT_MS)),
            }
        );
        for deadline in [500, 600_001] {
            let asked = json!({"program": "probe", "timeoutMs": deadline});
            let (_, policy) = exec_arguments(&asked, descriptor.timeout_ms).expect("a deadline");
            assert_eq!(
                policy,
                ExecTimePolicy {
                    explicit_deadline: Some(Duration::from_millis(deadline)),
                    idle: None,
                },
                "the caller's deadline replaces the default inactivity window"
            );
        }
    }

    /// The deadline a call asks for is the deadline the run uses: 250 ms must end a
    /// 10 s command, whatever the default is.
    #[tokio::test]
    async fn exec_runs_with_the_deadline_the_call_asked_for() {
        let dir = temp_dir("exec-timeout-honoured");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let (program, args) = if cfg!(windows) {
            ("cmd", vec!["/c", "ping", "-n", "10", "127.0.0.1"])
        } else {
            ("sh", vec!["-c", "sleep 10"])
        };
        let prepared = tool
            .prepare(
                &json!({"program": program, "args": args, "timeoutMs": 250}),
                &ctx,
            )
            .expect("prepare");
        let started = std::time::Instant::now();
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert!(
            started.elapsed() < std::time::Duration::from_secs(5),
            "250 ms must end the run, took {:?}",
            started.elapsed()
        );
        assert_eq!(execution.error_class, Some(ErrorClass::Timeout));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// An unattended run refuses an interpreter unless the operator granted interpreters in
    /// advance (`--allow-interpreters` answers that one ask), and the refusal the model sees
    /// is composed one layer up (`pet-loop`), so the tool's own channel is what it reads
    /// when choosing: its description must say execution may be unavailable *and* name the
    /// tools that are not.
    ///
    /// The names are checked against the real registry, so the hint cannot rot into
    /// pointing at a tool that no longer exists (a rename would fail this test).
    #[test]
    fn exec_run_names_the_alternative_when_execution_is_unavailable() {
        let description = ExecRun.descriptor().description;
        assert!(
            description.contains("unattended"),
            "the hint must say when execution is unavailable: {description:?}"
        );
        assert!(
            description.contains("refuses") || description.contains("refused"),
            "it must say the call is refused, not that it needs a flag: {description:?}"
        );
        let dir = temp_dir("exec-hint");
        let registry = crate::registry(&dir);
        let mut named = Vec::new();
        for (name, tool) in [
            ("fs.read", "fs.read"),
            ("fs.edit", "fs.edit"),
            ("doc.read", "doc.read"),
            ("doc.replace", "doc.replace"),
            ("fs.list", "fs.list"),
            ("fs.search", "fs.search"),
            ("fs.glob", "fs.glob"),
        ] {
            if description.contains(name) {
                assert!(
                    registry.get(tool).is_some(),
                    "{name} is named as an alternative but is not registered"
                );
                named.push(name);
            }
        }
        for required in ["doc.read", "doc.replace", "fs.read", "fs.edit"] {
            assert!(
                named.contains(&required),
                "the hint must name {required}: {description:?}"
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // exec.run: what the process tree did, not just the direct child
    // -----------------------------------------------------------------------

    /// The process-tree facts the answer carries, parsed.
    fn process_tree(execution: &ToolExecution) -> Value {
        execution
            .details
            .as_ref()
            .and_then(|details| details.get(PROCESS_TREE_KEY))
            .cloned()
            .unwrap_or(Value::Null)
    }

    /// A command that exits while the process it started keeps running is not a stopped
    /// tree. `quiescent = exit_status.is_some()` reported the direct child's exit as the
    /// whole tree's, so the answer claimed nothing was left behind while a grandchild
    /// still held the pipe — the reader then waited its grace out and the streams were
    /// recorded as "did not reach end of stream" on a run that had looked successful.
    #[cfg(windows)]
    #[tokio::test]
    async fn exec_run_stops_and_counts_a_descendant_the_command_left_behind() {
        let dir = temp_dir("exec-leftover");
        let helper = dir.join("leftover.cmd");
        std::fs::write(
            &helper,
            "@echo off\r\nstart \"\" /b ping -n 30 127.0.0.1\r\n",
        )
        .expect("helper script");
        let ctx = context(&dir, "operation:o1");
        let prepared = ExecRun
            .prepare(
                &json!({
                    "program": "cmd",
                    "args": ["/c", pet_kernel::paths::native_path(&normalized(&helper))],
                }),
                &ctx,
            )
            .expect("prepare");
        let execution = ExecRun.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let tree = process_tree(&execution);
        assert_eq!(
            tree["jobAssigned"],
            json!(true),
            "the child must be inside a job object from its first instruction: {tree}"
        );
        assert!(
            tree["leftoverProcesses"].as_u64().unwrap_or(0) >= 1,
            "the descendant that outlived the direct child must be counted: {tree}"
        );
        assert_eq!(
            tree["activeProcesses"],
            json!(0),
            "the job must be empty before quiescence is claimed: {tree}"
        );
        assert_eq!(tree["readersDrained"], json!(true), "{tree}");
        assert!(
            execution.execution_quiescent,
            "a proven-empty job is a quiescent run: {execution:?}"
        );
        assert!(
            !execution.summary.contains("did not reach end of stream"),
            "the descendants were stopped, so the pipes closed: {}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The same fact on the path that always asked for a kill: a cancellation must say
    /// that the whole tree was terminated and confirmed empty, not that a `taskkill`
    /// request was sent and hoped for.
    #[cfg(windows)]
    #[tokio::test]
    async fn a_cancelled_run_reports_the_tree_it_terminated() {
        let dir = temp_dir("exec-cancel-tree");
        let helper = dir.join("tree.cmd");
        std::fs::write(
            &helper,
            "@echo off\r\nstart \"\" /b ping -n 30 127.0.0.1\r\nping -n 30 127.0.0.1\r\n",
        )
        .expect("helper script");
        let ctx = context(&dir, "operation:o1");
        let prepared = ExecRun
            .prepare(
                &json!({
                    "program": "cmd",
                    "args": ["/c", pet_kernel::paths::native_path(&normalized(&helper))],
                }),
                &ctx,
            )
            .expect("prepare");
        let cancel = CancelToken::new();
        let token = cancel.clone();
        tokio::spawn(async move {
            tokio::time::sleep(std::time::Duration::from_millis(300)).await;
            token.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        });
        let execution = tokio::time::timeout(
            std::time::Duration::from_secs(10),
            ExecRun.execute(&prepared, ctx, cancel),
        )
        .await
        .expect("the call must return once the tree is gone");
        assert_eq!(
            execution.outcome,
            Outcome::CancelledQuiescent,
            "{execution:?}"
        );
        let tree = process_tree(&execution);
        assert_eq!(tree["terminationRequested"], json!(true), "{tree}");
        assert_eq!(tree["activeProcesses"], json!(0), "{tree}");
        assert_eq!(tree["readersDrained"], json!(true), "{tree}");
        assert!(execution.execution_quiescent, "{execution:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // exec.run: complete capture, bounded preview
    // -----------------------------------------------------------------------

    /// `exec.run` hands over a JSON envelope; the *complete* streams ride in it, which
    /// is what makes the blob at `outputRef` the whole output instead of an excerpt.
    fn exec_report(execution: &ToolExecution) -> Value {
        serde_json::from_slice(
            execution
                .output
                .as_deref()
                .expect("the exec result carries an envelope"),
        )
        .expect("the exec result is a JSON envelope")
    }

    /// The body the preview is a window over: stdout, then stderr under its own label.
    /// stderr is last, which is exactly the position a head-only cut used to destroy
    /// first, so every test below reads the body in that order.
    fn exec_body(report: &Value) -> String {
        let stdout = report["stdoutText"].as_str().unwrap_or_default();
        let stderr = report["stderrText"].as_str().unwrap_or_default();
        if stderr.is_empty() {
            stdout.to_string()
        } else {
            format!("{stdout}\n[stderr]\n{stderr}")
        }
    }

    /// The envelope `exec_envelope` writes, as far as `attach_read_back` reads it.
    fn exec_envelope_fixture(stdout_text: &str, cursor: usize, stdout_encoding: &str) -> Value {
        json!({
            "captureLimitBytes": EXEC_CAPTURE_LIMIT_BYTES,
            "captureOmittedBytes": 0,
            "preview": {
                "complete": false,
                "headChars": cursor,
                "head": stdout_text.chars().take(cursor).collect::<String>(),
                "nextStartChar": cursor,
                "totalChars": stdout_text.chars().count(),
            },
            "stderr": {"encoding": "utf-8"},
            "stderrText": "",
            "stdout": {"encoding": stdout_encoding},
            "stdoutText": stdout_text,
        })
    }

    /// A stream that is not UTF-8 is recorded byte-for-byte in Latin-1, so what lands in the
    /// scratchpad is the *text* and not the program's raw bytes. The block has to say which of
    /// the two the file is: two digests that were never going to match, compared without a word
    /// of explanation, read as corruption.
    #[test]
    fn a_stream_that_is_not_utf8_says_the_read_back_file_is_the_recorded_text() {
        let dir = temp_dir("read-back-latin1");
        let line = "ÿþÿþÿþÿþ\n";
        let stdout_text: String = std::iter::repeat_n(line, 2_000).collect();
        let envelope = exec_envelope_fixture(&stdout_text, 10, "latin1");
        let recorded = serde_json::to_vec(&envelope).expect("envelope");

        let attached = attach_read_back(recorded, &normalized(&dir));
        assert!(attached.block.is_some(), "{}", attached.note);
        let block = attached.block.clone().expect("a block");
        let path = PathBuf::from(block["path"].as_str().expect("a path"));
        assert_eq!(
            std::fs::read(&path).expect("the read-back file"),
            stdout_text.as_bytes(),
            "the file is the recorded text, byte for byte"
        );
        assert!(
            block["note"]
                .as_str()
                .unwrap_or_default()
                .contains("Latin-1"),
            "the answer says which of the two the file is: {block}"
        );
        assert_eq!(block["nextStartChar"], json!(10));
        assert_eq!(
            block["nextStartLine"],
            json!(2),
            "the cursor is in characters of the body, and its line is what fs.read takes: {block}"
        );
        let delivered: Value = serde_json::from_slice(&attached.recorded).expect("json");
        assert_eq!(
            delivered[READ_BACK_KEY], block,
            "the envelope the model receives carries the same block the details do"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Nothing that is not the body of a truncated answer gets a path: a recorded result the
    /// tool cannot reassemble says so instead of naming a file whose bytes are not the output.
    #[test]
    fn a_recorded_result_that_cannot_be_reassembled_names_no_path() {
        let dir = temp_dir("read-back-unavailable");
        let workspace = normalized(&dir);

        let garbled = attach_read_back(b"not an envelope".to_vec(), &workspace);
        assert!(garbled.block.is_none(), "{}", garbled.note);
        assert!(
            garbled.note.contains("envelope this tool writes"),
            "{}",
            garbled.note
        );

        let empty = attach_read_back(
            serde_json::to_vec(&exec_envelope_fixture("", 0, "utf-8")).expect("envelope"),
            &workspace,
        );
        assert!(empty.block.is_none(), "{}", empty.note);
        assert!(empty.note.contains("empty"), "{}", empty.note);
        assert!(
            !dir.join(scratch::SCRATCH_DIR).exists(),
            "and nothing was created in the workspace"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    fn delivered_prefix(output: &[u8]) -> String {
        String::from_utf8_lossy(output)
            .chars()
            .take(DELIVERED_TOOL_TEXT_CHARS)
            .collect()
    }

    fn flood_file(dir: &Path) -> (PathBuf, String) {
        let big = dir.join("big.txt");
        let content = "0123456789abcdef".repeat(4096);
        std::fs::write(&big, &content).expect("big file");
        (big, content)
    }

    /// A command that copies a file to stdout, so a test controls the exact bytes.
    fn print_file_arguments(file: &Path) -> (&'static str, Value) {
        if cfg!(windows) {
            (
                "cmd",
                json!([
                    "/c",
                    "type",
                    pet_kernel::paths::native_path(&pet_kernel::paths::display_path(file))
                ]),
            )
        } else {
            ("cat", json!([pet_kernel::paths::display_path(file)]))
        }
    }

    #[tokio::test]
    async fn exec_read_back_continues_inside_a_long_line() {
        let dir = temp_dir("exec-long-line-read-back");
        let (big, content) = flood_file(&dir);
        let (program, args) = print_file_arguments(&big);
        let ctx = context(&dir, "operation:exec-long-line");
        let prepared = ExecRun
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .unwrap();
        let result = ExecRun
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        let report = exec_report(&result);
        let read_back = &report[READ_BACK_KEY];
        let cursor = read_back["nextStartChar"].as_u64().unwrap() as usize;
        let path = read_back["path"].as_str().unwrap();
        assert_eq!(std::fs::read(path).unwrap(), content.as_bytes());
        let reader = FsRead::default();
        let original_args = json!({"path": path, "startLine": 1});
        let prepared = reader.prepare(&original_args, &ctx).unwrap();
        let original = reader
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        let details = original.details.unwrap();
        assert_eq!(details["lineCut"], true);
        assert_eq!(details["nextStartLine"], Value::Null);
        let continuation = &read_back["continuation"];
        assert_eq!(continuation["tool"], "doc.read",
            "{}-byte single line, cursor={cursor}: fs.read only returns {} numbered chars and has no next line",
            content.len(), details["charsReturned"]);
        let mut args = continuation["arguments"].clone();
        let tool = DocRead::default();
        let mut start = cursor;
        for _ in 0..8 {
            let prepared = tool.prepare(&args, &ctx).unwrap();
            let next = tool
                .execute(&prepared, ctx.clone(), CancelToken::new())
                .await;
            assert_eq!(next.outcome, Outcome::Succeeded, "{}", next.summary);
            let report: Value = serde_json::from_slice(next.output.as_deref().unwrap()).unwrap();
            let shown = report["text"].as_str().unwrap();
            assert!(!shown.is_empty());
            let end = start + shown.len();
            assert_eq!(shown, &content[start..end]);
            eprintln!(
                "exec: {} bytes, fs.read returned {} numbered chars; continuation {start} -> {end}",
                content.len(),
                details["charsReturned"]
            );
            start = end;
            if report["hasMore"] == false {
                break;
            }
            assert_eq!(report["nextStartChar"], end);
            args["startChar"] = report["nextStartChar"].clone();
        }
        assert_eq!(start, content.len());
        assert!(
            result.summary.contains("cannot continue by line"),
            "{}",
            result.summary
        );
        assert!(
            delivered_prefix(result.output.as_deref().unwrap()).contains("cannot continue by line")
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The envelope must carry the complete output, and the answer the model reads must
    /// be a bounded preview that states, in numbers, what it left out.
    ///
    /// Before this, stdout and stderr were concatenated and truncated to
    /// `maxOutputBytes` from the head: stderr came last, so it was the first thing
    /// destroyed, and the 16 KiB that survived was the only copy that ever existed.
    #[tokio::test]
    async fn exec_run_keeps_the_complete_output_and_reports_a_bounded_preview() {
        let dir = temp_dir("exec-flood");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let budget = EXEC_INLINE_BUDGET_BYTES;
        assert_eq!(budget, 16 * 1024, "serialized preview budget in bytes");
        assert_eq!(pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CHARS, 6_000);
        assert_eq!(DELIVERED_TOOL_TEXT_CHARS, 24_000);

        // A small call: nothing is left out, and both streams keep their own identity.
        let helper = dir.join("both.cmd");
        std::fs::write(
            &helper,
            "@echo off
echo out-line
echo err-line 1>&2
",
        )
        .expect("helper script");
        let helper_path = pet_kernel::paths::native_path(&pet_kernel::paths::display_path(&helper));
        let (program, args) = if cfg!(windows) {
            ("cmd", vec!["/c".to_string(), helper_path])
        } else {
            ("sh", vec![helper_path])
        };
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("prepare");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let report = exec_report(&execution);
        assert_eq!(report["preview"]["complete"], json!(true), "{report}");
        assert_eq!(report["preview"]["omittedChars"], json!(0), "{report}");
        assert!(
            report["stdoutText"]
                .as_str()
                .unwrap_or_default()
                .contains("out-line"),
            "{report}"
        );
        assert!(
            report["stderrText"]
                .as_str()
                .unwrap_or_default()
                .contains("err-line"),
            "stderr is recorded as its own stream: {report}"
        );
        assert!(exec_body(&report).contains("[stderr]"), "{report}");
        assert_eq!(report["stdout"]["truncated"], json!(false), "{report}");
        assert_eq!(report["stderr"]["truncated"], json!(false), "{report}");
        assert!(!execution.truncated);
        assert_eq!(
            execution.output_digest,
            Some(sha256_digest(
                execution.output.as_deref().unwrap_or_default()
            )),
            "the digest describes the bytes that were recorded"
        );

        // A flood: 64 KiB of stdout against a 16 KiB inline budget.
        let (big, content) = flood_file(&dir);
        let (program, args) = print_file_arguments(&big);
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("prepare");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let report = exec_report(&execution);

        // The complete output is inside the envelope — the loop lands exactly these
        // bytes at `outputRef`, so the reference points at all 65 536 of them.
        assert_eq!(report["stdout"]["bytes"], json!(content.len()), "{report}");
        assert_eq!(
            report["stdout"]["capturedBytes"],
            json!(content.len()),
            "{report}"
        );
        assert_eq!(
            report["stdoutText"].as_str(),
            Some(content.as_str()),
            "the whole stream is recorded, not an excerpt"
        );
        assert_eq!(
            report["stdout"]["sha256"],
            json!(sha256_digest(content.as_bytes())),
            "the stream digest is over the bytes the program wrote"
        );
        assert_eq!(report["captureOmittedBytes"], json!(0), "{report}");

        // The answer itself is bounded: the inline byte budget and the delivery
        // layer's character ceiling both apply to the part that must arrive whole —
        // the metadata up to the end of the preview block.
        let output = execution.output.clone().expect("output");
        let serialized = String::from_utf8(output.clone()).expect("the envelope is UTF-8 JSON");
        let preview_json =
            serde_json::to_string(&report["preview"]).expect("the preview serializes");
        assert!(
            delivered_prefix(&output).contains(&preview_json),
            "the whole preview block must survive the character cut: {preview_json}"
        );
        let prefix_end = serialized
            .find(&preview_json)
            .expect("the preview is inside the envelope")
            + preview_json.len();
        assert!(
            prefix_end <= budget,
            "the metadata and preview must fit the inline budget: {prefix_end} bytes of {budget}"
        );

        // And the preview says, in numbers, what it is not showing.
        let preview = &report["preview"];
        let body_chars = exec_body(&report).chars().count();
        assert_eq!(preview["totalChars"], json!(body_chars), "{preview}");
        assert_eq!(preview["complete"], json!(false), "{preview}");
        let head_chars = preview["headChars"].as_u64().expect("headChars") as usize;
        let tail_chars = preview["tailChars"].as_u64().expect("tailChars") as usize;
        let omitted = preview["omittedChars"].as_u64().expect("omittedChars") as usize;
        assert!(head_chars > 0 && tail_chars > 0, "{preview}");
        assert_eq!(head_chars + omitted + tail_chars, body_chars, "{preview}");
        assert!(omitted > 0, "a 64 KiB flood cannot arrive whole: {preview}");
        assert_eq!(
            preview["omittedBytes"],
            json!(omitted),
            "ASCII: one byte per character"
        );
        assert!(
            execution.truncated,
            "the inline answer is not the whole output"
        );
        assert_eq!(
            execution.output_digest,
            Some(sha256_digest(&output)),
            "the digest describes exactly the bytes that were kept"
        );
        assert_ne!(
            execution.output_digest,
            Some(sha256_digest(
                preview["head"].as_str().unwrap_or_default().as_bytes()
            )),
            "the digest is over the complete output, never over the preview"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A preview is trustworthy only if its pieces reassemble the original body: the
    /// head is a prefix, the tail is a suffix, and the stated omission is exactly the
    /// span between them. That is what lets a reader who has the recorded output put
    /// the answer back together, byte for byte.
    #[tokio::test]
    async fn the_head_the_stated_omission_and_the_tail_reassemble_the_body() {
        let dir = temp_dir("exec-reassemble");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let (big, _) = flood_file(&dir);
        let (program, args) = print_file_arguments(&big);
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("prepare");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let report = exec_report(&execution);
        let body = exec_body(&report);
        let preview = &report["preview"];
        let head = preview["head"].as_str().expect("head");
        let tail = preview["tail"].as_str().expect("tail");
        let head_chars = preview["headChars"].as_u64().expect("headChars") as usize;
        let tail_start = preview["tailStartChar"].as_u64().expect("tailStartChar") as usize;
        let from = preview["omittedFromChar"].as_u64().expect("from") as usize;
        let to = preview["omittedToChar"].as_u64().expect("to") as usize;
        let total = preview["totalChars"].as_u64().expect("totalChars") as usize;

        let chars: Vec<char> = body.chars().collect();
        assert_eq!(chars.len(), total, "totalChars is the whole body");
        assert_eq!(
            head,
            chars[..head_chars].iter().collect::<String>(),
            "the head is a real prefix"
        );
        assert_eq!(from, head_chars, "the omission starts where the head ends");
        assert_eq!(to, tail_start, "the omission ends where the tail starts");
        assert_eq!(
            tail,
            chars[tail_start..].iter().collect::<String>(),
            "the tail is a real suffix"
        );
        let mut reassembled = head.to_string();
        reassembled.extend(chars[from..to].iter());
        reassembled.push_str(tail);
        assert_eq!(
            reassembled, body,
            "head + the stated omission + tail is the original body"
        );
        let notes = preview["note"].as_str().expect("note");
        assert!(
            notes.contains(&preview["omittedChars"].to_string()),
            "the note states how much is omitted: {notes}"
        );
        assert!(
            notes.contains("complete output") || notes.contains("recorded"),
            "the note says where the rest is: {notes}"
        );
        // The cursor is stated in the paging tools' unit too, so a reader of the recorded
        // output knows where continuing would start.
        assert_eq!(
            preview["nextStartChar"].as_u64(),
            Some(head_chars as u64),
            "the cursor names the first character the answer did not show: {preview}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// JSON escaping can cost six bytes per byte (a control byte becomes `\u0000`), so
    /// the capture ceiling alone does not bound what is *recorded*. A control-byte flood
    /// must still leave a bounded envelope, with the bytes that did not fit counted
    /// rather than assumed away — and what is recorded must decode back exactly.
    #[tokio::test]
    async fn a_control_byte_flood_is_recorded_within_the_envelope_ceiling() {
        let dir = temp_dir("exec-escape");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let file = dir.join("control.bin");
        // 512 KiB of 0x01 escapes to about 3 MiB of JSON, past the 2 MiB recorded
        // ceiling, so the trim has to run.
        let bytes = EXEC_RECORDED_LIMIT_BYTES / 4;
        std::fs::write(&file, vec![0x01u8; bytes]).expect("control bytes");
        let (program, args) = print_file_arguments(&file);
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("prepare");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let output = execution.output.clone().expect("output");
        let report = exec_report(&execution);
        assert_eq!(
            report["stdout"]["bytes"],
            json!(bytes),
            "the observed count is the whole output: {report}"
        );
        assert_eq!(
            report["stdout"]["truncated"],
            json!(true),
            "what did not fit is stated: {report}"
        );
        assert!(
            report["captureOmittedBytes"].as_u64().unwrap_or(0) > 0,
            "the bytes that did not fit are counted: {report}"
        );
        assert!(
            output.len() <= EXEC_RECORDED_LIMIT_BYTES + EXEC_INLINE_BUDGET_BYTES,
            "the recorded envelope stays bounded: {} bytes",
            output.len()
        );
        let kept = report["stdout"]["capturedBytes"].as_u64().unwrap_or(0);
        let text = report["stdoutText"].as_str().expect("stdoutText");
        let decoded = decode_stream_text(text, "utf-8").expect("utf-8 decoding is total");
        assert_eq!(
            decoded.len() as u64,
            kept,
            "the recorded text decodes back to exactly the bytes that were kept"
        );
        assert_eq!(
            report["stdout"]["sha256"],
            json!(sha256_digest(&decoded)),
            "the digest is over the bytes that were kept: {report}"
        );
        assert!(execution.truncated);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// stderr sits at the end of the body, so it is the first casualty of a head-only
    /// cut. The preview must keep it visible even while stdout floods.
    #[tokio::test]
    async fn stderr_survives_a_stdout_flood_even_though_it_comes_last() {
        let dir = temp_dir("exec-stderr-tail");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let (big, _) = flood_file(&dir);
        let helper = dir.join("flood.cmd");
        std::fs::write(
            &helper,
            format!(
                "@echo off\ntype \"{}\"\necho err-line 1>&2\n",
                pet_kernel::paths::display_path(&big)
            ),
        )
        .expect("helper script");
        let helper_path = pet_kernel::paths::native_path(&pet_kernel::paths::display_path(&helper));
        let (program, args) = if cfg!(windows) {
            ("cmd", json!(["/c", helper_path]))
        } else {
            ("sh", json!([helper_path]))
        };
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("prepare");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let report = exec_report(&execution);
        let stderr = report["stderrText"].as_str().unwrap_or_default();
        assert!(stderr.contains("err-line"), "{report}");
        assert_eq!(
            report["stderr"]["bytes"],
            json!(stderr.len()),
            "stderr keeps its own byte count: {report}"
        );
        let tail = report["preview"]["tail"].as_str().unwrap_or_default();
        assert!(
            tail.contains("err-line"),
            "stderr must survive in the tail, not be the first thing dropped: {report}"
        );
        assert!(tail.contains("[stderr]"), "{report}");
        let prefix = delivered_prefix(execution.output.as_deref().unwrap_or_default());
        assert!(
            prefix.contains("err-line"),
            "a 64 KiB stdout must not push stderr out of the delivered answer: {prefix}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A program can write more than the capture ceiling. The answer must stay bounded
    /// (the pipe is still drained, so the child never blocks), the bytes that were
    /// dropped must be counted instead of implied, and the limit itself must be named.
    #[tokio::test]
    async fn a_flood_over_the_capture_ceiling_names_the_limit_it_hit() {
        let dir = temp_dir("exec-ceiling");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let big = dir.join("huge.txt");
        let bytes = EXEC_CAPTURE_LIMIT_BYTES + 200_000;
        std::fs::write(&big, "x".repeat(bytes)).expect("huge file");
        let (program, args) = print_file_arguments(&big);
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("prepare");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "draining the pipe past the ceiling keeps the child from blocking: {execution:?}"
        );
        let report = exec_report(&execution);
        assert_eq!(
            report["stdout"]["bytes"],
            json!(bytes),
            "the observed byte count is the whole output, not the retained part: {report}"
        );
        assert_eq!(
            report["stdout"]["capturedBytes"],
            json!(EXEC_CAPTURE_LIMIT_BYTES),
            "{report}"
        );
        assert_eq!(report["stdout"]["truncated"], json!(true), "{report}");
        assert_eq!(
            report["captureOmittedBytes"],
            json!(bytes - EXEC_CAPTURE_LIMIT_BYTES),
            "the bytes that were not retained are counted, never implied to be zero: {report}"
        );
        assert_eq!(
            report["captureLimitBytes"],
            json!(EXEC_CAPTURE_LIMIT_BYTES),
            "the limit that was hit is named: {report}"
        );
        assert!(execution.truncated, "a bounded capture says it was bounded");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Output is bytes, not text: a stream that is not valid UTF-8 must still survive
    /// byte for byte, and its digest must describe the bytes the program wrote.
    #[tokio::test]
    async fn a_non_utf8_stream_is_preserved_byte_for_byte() {
        let dir = temp_dir("exec-binary");
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let raw: Vec<u8> = vec![b'a', b'b', 0xff, 0xfe, 0x80, 0x00, b'c', b'd', b'\r', b'\n'];
        let file = dir.join("raw.bin");
        std::fs::write(&file, &raw).expect("raw file");
        let (program, args) = print_file_arguments(&file);
        let prepared = tool
            .prepare(&json!({"program": program, "args": args}), &ctx)
            .expect("prepare");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let report = exec_report(&execution);
        assert_eq!(
            report["stdout"]["bytes"],
            json!(raw.len()),
            "every byte is counted: {report}"
        );
        assert_eq!(
            report["stdout"]["sha256"],
            json!(sha256_digest(&raw)),
            "the digest is over the raw bytes: {report}"
        );
        assert_eq!(
            report["stdout"]["encoding"],
            json!("latin1"),
            "a stream that is not UTF-8 says how it was recorded: {report}"
        );
        let text = report["stdoutText"].as_str().expect("stdoutText");
        let recovered = decode_stream_text(text, "latin1").expect("latin1 decoding is total");
        assert_eq!(
            recovered, raw,
            "the recorded text decodes back to the bytes"
        );
        assert_eq!(
            report["stdout"]["capturedBytes"],
            json!(raw.len()),
            "{report}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A cancelled run used to claim `sha256: e3b0c442...` — the digest of the empty
    /// string — for output it had actually captured. The recorded digest has to
    /// describe what was recorded, and the envelope has to name the interruption.
    #[tokio::test]
    async fn a_cancelled_run_reports_a_true_digest_and_what_it_captured() {
        let dir = temp_dir("exec-cancel-digest");
        let helper = dir.join("chatty.cmd");
        if cfg!(windows) {
            std::fs::write(
                &helper,
                "@echo off\r\necho before-stop\r\ncopy /y nul wrote.txt >nul\r\nping -n 8 127.0.0.1 >nul\r\n",
            )
            .expect("helper script");
        } else {
            std::fs::write(
                &helper,
                "#!/bin/sh\necho before-stop\n: > wrote.txt\nsleep 5\n",
            )
            .expect("helper");
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = std::fs::set_permissions(&helper, std::fs::Permissions::from_mode(0o755));
            }
        }
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let prepared = tool
            .prepare(
                &json!({
                    "program": if cfg!(windows) { "cmd" } else { "sh" },
                    "args": if cfg!(windows) {
                        json!(["/c", pet_kernel::paths::display_path(&helper)])
                    } else {
                        json!([pet_kernel::paths::display_path(&helper)])
                    },
                }),
                &ctx,
            )
            .expect("prepare");
        let cancel = CancelToken::new();
        let token = cancel.clone();
        // The stop is issued on a real process event, never on the clock: the helper writes
        // its marker only after `echo before-stop` returned, so those bytes are already on
        // their way to the pipe. A fixed wait here *was* the flake — under load the
        // pre-spawn workspace scan (and cmd's own startup) could outlast it, the child was
        // killed before it wrote anything, and the empty capture then said nothing about
        // whether the tool keeps what it read.
        let marker = dir.join("wrote.txt");
        std::thread::spawn(move || {
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(8);
            while !marker.exists() {
                if std::time::Instant::now() >= deadline {
                    break;
                }
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            token.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        });
        let execution = tokio::time::timeout(
            std::time::Duration::from_secs(10),
            tool.execute(&prepared, ctx, cancel),
        )
        .await
        .expect("the tool must return after the tree is killed");
        assert_eq!(
            execution.outcome,
            Outcome::CancelledQuiescent,
            "{execution:?}"
        );
        let output = execution.output.clone().expect("captured output");
        assert_eq!(
            execution.output_digest,
            Some(sha256_digest(&output)),
            "the digest describes the bytes that were recorded"
        );
        assert_ne!(
            execution.output_digest,
            Some(sha256_digest(b"")),
            "a cancelled run with output must not claim the digest of nothing"
        );
        let report = exec_report(&execution);
        assert_eq!(report["interrupted"], json!("cancelled"), "{report}");
        assert_eq!(report["outcome"], json!("cancelled"), "{report}");
        assert!(
            report["stdoutText"]
                .as_str()
                .unwrap_or_default()
                .contains("before-stop"),
            "what the program managed to write is kept: {report}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The grandchild is the hard case: it inherits the stdout pipe, so if the tree
    /// were not killed the read at the end would block forever. A test timeout turns
    /// that hang into a failure instead of a stuck suite.
    #[tokio::test]
    async fn a_cancelled_command_does_not_leave_a_grandchild_holding_the_pipe() {
        let dir = temp_dir("exec-tree");
        let helper = dir.join("tree.cmd");
        if cfg!(windows) {
            std::fs::write(
                &helper,
                "@echo off\r\nstart \"\" /b ping -n 12 127.0.0.1\r\nping -n 12 127.0.0.1\r\n",
            )
            .expect("helper script");
        } else {
            std::fs::write(&helper, "#!/bin/sh\nsleep 12 &\nsleep 12\n").expect("helper script");
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = std::fs::set_permissions(&helper, std::fs::Permissions::from_mode(0o755));
            }
        }
        let ctx = context(&dir, "operation:o1");
        let tool = ExecRun;
        let prepared = tool
            .prepare(
                &json!({
                    "program": if cfg!(windows) { "cmd" } else { "sh" },
                    "args": if cfg!(windows) {
                        json!(["/c", pet_kernel::paths::display_path(&helper)])
                    } else {
                        json!([pet_kernel::paths::display_path(&helper)])
                    },
                }),
                &ctx,
            )
            .expect("prepare");
        let cancel = CancelToken::new();
        let token = cancel.clone();
        tokio::spawn(async move {
            tokio::time::sleep(std::time::Duration::from_millis(300)).await;
            token.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        });
        let execution = tokio::time::timeout(
            std::time::Duration::from_secs(10),
            tool.execute(&prepared, ctx, cancel),
        )
        .await
        .expect("the tool must return after the tree is killed, not block on the pipe");
        assert_eq!(
            execution.outcome,
            Outcome::CancelledQuiescent,
            "{execution:?}"
        );
        assert!(execution.execution_quiescent);
        let _ = std::fs::remove_dir_all(&dir);
    }
    /// The directory a command runs in is the turn's workspace, not whatever directory
    /// the service process happened to be started from: a relative path in the command
    /// used to land outside the fence.
    #[tokio::test]
    async fn exec_run_runs_in_the_workspace_by_default() {
        let dir = temp_dir("exec-cwd-default");
        let workspace = dir.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let ctx = context(&workspace, "operation:o1");
        let helper = workspace.join("relative.cmd");
        std::fs::write(&helper, "@echo off\r\necho here > landed.txt\r\n").expect("helper");
        let tool = ExecRun;
        let prepared = tool
            .prepare(
                &json!({
                    "program": if cfg!(windows) { "cmd" } else { "sh" },
                    "args": if cfg!(windows) {
                        json!(["/c", pet_kernel::paths::native_path(&normalized(&helper))])
                    } else {
                        json!([pet_kernel::paths::native_path(&normalized(&helper))])
                    },
                }),
                &ctx,
            )
            .expect("prepare");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(
            workspace.join("landed.txt").is_file(),
            "a relative path in the command must land in the workspace"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The call record carries the directory the command actually runs in, resolved by this
    /// tool: the default is the workspace, a relative `cwd` is resolved against it, and a
    /// later reader may not have to guess from an absent or relative argument.
    #[test]
    fn exec_run_records_the_resolved_working_directory_on_the_call() {
        let dir = temp_dir("exec-cwd-recorded");
        let workspace = dir.join("workspace");
        let sub = workspace.join("sub");
        std::fs::create_dir_all(&sub).expect("sub");
        let ctx = context(&workspace, "operation:o1");
        let tool = ExecRun;

        let default = tool
            .prepare(&json!({"program": "findstr"}), &ctx)
            .expect("prepare");
        assert_eq!(
            default.exec.as_ref().and_then(|exec| exec.cwd.clone()),
            Some(normalized(&workspace)),
            "an omitted cwd is the workspace, recorded as such"
        );

        let explicit = tool
            .prepare(&json!({"program": "findstr", "cwd": "sub"}), &ctx)
            .expect("prepare");
        assert_eq!(
            explicit.exec.as_ref().and_then(|exec| exec.cwd.clone()),
            Some(normalized(&sub)),
            "a relative cwd is recorded after resolution"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// An explicit `cwd` inside the workspace is honoured: that is how a command is
    /// pointed at a subdirectory of its own task instead of the workspace root.
    #[tokio::test]
    async fn exec_run_uses_an_explicit_cwd_inside_the_workspace() {
        let dir = temp_dir("exec-cwd-explicit");
        let workspace = dir.join("workspace");
        let sub = workspace.join("sub");
        std::fs::create_dir_all(&sub).expect("sub");
        let ctx = context(&workspace, "operation:o1");
        let helper = workspace.join("relative.cmd");
        std::fs::write(&helper, "@echo off\r\necho here > landed.txt\r\n").expect("helper");
        let tool = ExecRun;
        let prepared = tool
            .prepare(
                &json!({
                    "program": if cfg!(windows) { "cmd" } else { "sh" },
                    "args": if cfg!(windows) {
                        json!(["/c", pet_kernel::paths::native_path(&normalized(&helper))])
                    } else {
                        json!([pet_kernel::paths::native_path(&normalized(&helper))])
                    },
                    "cwd": normalized(&sub),
                }),
                &ctx,
            )
            .expect("prepare");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(
            sub.join("landed.txt").is_file(),
            "the explicit cwd decides where relative paths land"
        );
        assert!(
            !workspace.join("landed.txt").exists(),
            "and the workspace root does not also get the file"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A directory outside the workspace is refused at prepare time: a relative path in
    /// the command would otherwise write past the fence (permission.md P37).
    #[tokio::test]
    async fn a_cwd_outside_the_workspace_is_refused_before_anything_runs() {
        let dir = temp_dir("exec-cwd-outside");
        let workspace = dir.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let outside = dir.join("elsewhere");
        std::fs::create_dir_all(&outside).expect("outside");
        let ctx = context(&workspace, "operation:o1");
        let helper = workspace.join("relative.cmd");
        std::fs::write(&helper, "@echo off\r\necho here > landed.txt\r\n").expect("helper");
        let tool = ExecRun;
        let error = tool
            .prepare(
                &json!({
                    "program": if cfg!(windows) { "cmd" } else { "sh" },
                    "args": if cfg!(windows) {
                        json!(["/c", pet_kernel::paths::native_path(&normalized(&helper))])
                    } else {
                        json!([pet_kernel::paths::native_path(&normalized(&helper))])
                    },
                    "cwd": normalized(&outside),
                }),
                &ctx,
            )
            .expect_err("a cwd outside the workspace must not be dispatched");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(error.message.contains("outside the workspace"), "{error:?}");
        assert!(
            !outside.join("landed.txt").exists() && !workspace.join("landed.txt").exists(),
            "nothing ran, so nothing was written anywhere"
        );

        // A malformed cwd is refused by the same gate, not passed to the OS.
        for bad in ["C:/a/../b", "\\\\server\\share\\\\..\\..\\x", "../escape"] {
            assert!(
                tool.prepare(
                    &json!({
                        "program": if cfg!(windows) { "cmd" } else { "sh" },
                        "args": [],
                        "cwd": bad,
                    }),
                    &ctx,
                )
                .is_err(),
                "{bad} must be refused"
            );
        }

        // A *relative* cwd is ordinary: it resolves inside the workspace, the same way
        // the file tools resolve a relative path.
        std::fs::create_dir_all(workspace.join("relative/dir")).expect("relative dir");
        let prepared = tool
            .prepare(
                &json!({
                    "program": if cfg!(windows) { "cmd" } else { "sh" },
                    "args": [],
                    "cwd": "relative/dir",
                }),
                &ctx,
            )
            .expect("a relative cwd inside the workspace is usable");
        let _ = prepared;
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[cfg(windows)]
    #[test]
    fn a_backslash_path_from_the_model_is_folded_to_the_contract_form() {
        // Windows is where a real model writes `D:\work\note.txt`; the contract's
        // form uses `/`, and refusing the platform spelling made every fs call fail.
        let dir = temp_dir("backslash");
        let file = dir.join("note.txt");
        let backslashed = normalized(&file).replace('/', "\\");
        assert!(backslashed.contains('\\'), "{backslashed}");
        let args = json!({"path": backslashed, "content": "hello"});
        let ctx = context(&dir, "operation:o1");
        let prepared = FsWrite
            .prepare(&args, &ctx)
            .expect("the platform spelling is accepted");
        let observation = prepared.observation.as_ref().expect("observation");
        assert_eq!(observation.normalized, normalized(&file));
        assert!(!observation.normalized.contains('\\'));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn an_unusable_path_says_how_to_write_it() {
        let dir = temp_dir("hint");
        let ctx = context(&dir, "operation:o1");
        // A relative path is ordinary now; what still has to be explained is a climb.
        let error = FsWrite
            .prepare(&json!({"path": "../note.txt", "content": "x"}), &ctx)
            .expect_err("a climb out of the workspace is refused");
        let message = error.message.clone();
        assert!(message.to_lowercase().contains("climb"), "{message}");
        assert!(
            message.contains("workspace root"),
            "the message names the root it was resolved against: {message}"
        );
        assert!(
            message.contains("../note.txt"),
            "the offending value is echoed: {message}"
        );

        // And the hint for a genuinely malformed spelling still teaches the separator.
        let error = FsWrite
            .prepare(&json!({"path": "note.txt", "content": "x"}), &ctx)
            .err();
        assert!(error.is_none(), "a plain relative path is accepted now");
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // B14/F15: the probe is a test tool, not a production capability
    // -----------------------------------------------------------------------

    /// A tool a model can name in a production turn is a capability. `test.sleep` exists to
    /// hold a turn open while a test cancels or kills it, so it must not be one — and the
    /// doc comment claiming an environment gate (`PET_HARNESS_TEST_TOOLS=1`) described a
    /// switch that was never implemented, which is worse than no comment: it told a reader
    /// the surface was closed while `registry()` registered it unconditionally.
    #[test]
    fn the_production_registry_offers_no_test_surface() {
        let dir = temp_dir("prod-schema");
        let production = crate::registry(&dir);
        let names = production.names();
        assert!(
            names.iter().all(|name| !name.starts_with("test.")),
            "the production schema must not carry a test tool: {names:?}"
        );
        assert!(
            production.get("test.sleep").is_none(),
            "test.sleep is a test tool, not a production one"
        );
        // The whole surface, pinned: adding a tool a model can call is a deliberate edit to
        // this list, not a side effect of registering something somewhere.
        //
        // The three CAP2 tools are here on purpose (B10/B11): `web.fetch` reads a public page,
        // and `skill.list` / `skill.read` scan and load local skill documents. The three that
        // need something only the host has are **absent** — `recall` (a log), `web.search` (a
        // declared backend) and `skill.update` (somewhere to persist the decision) — and the
        // assertion below says so, because "absent when it has nothing behind it" is the whole
        // point of that split.
        assert_eq!(
            names,
            vec![
                "doc.read",
                "doc.replace",
                // The background trio (W19): a process that outlives the call needs an owner,
                // and these three are that owner's whole interface. They are part of the
                // production surface because "start a server and look at it" is a real task —
                // `exec.list` is a read, `exec.start`/`exec.stop` carry `exec.run`'s effect
                // class and approval.
                "exec.list",
                "exec.run",
                "exec.start",
                "exec.stop",
                "fs.edit",
                "fs.glob",
                "fs.list",
                "fs.read",
                "fs.search",
                "fs.write",
                "plan.update",
                "skill.list",
                "skill.read",
                // W16-D5B: asking the person belongs to the base surface, not to an optional
                // capability — a turn that needs one fact from its user has to be able to ask
                // it, and the ask is bounded, durable and cancellable in the loop.
                "user.ask",
                "web.fetch",
            ],
            "the production schema is a snapshot: {names:?}"
        );
        for absent in ["recall", "web.search", "skill.update", "test.sleep"] {
            assert!(
                production.get(absent).is_none(),
                "{absent} needs a host port and must not appear without one"
            );
        }
        // The knob goes with the tool: no production descriptor may keep advertising it.
        for name in names {
            let descriptor = production.get(&name).expect("registered").descriptor();
            let parameters = serde_json::to_string(&descriptor.parameters).unwrap_or_default();
            assert!(
                !parameters.contains("\"ms\""),
                "{name} still carries the probe's parameter"
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The probe is still reachable — explicitly, through the constructor a test opts into —
    /// and it bounds the sleep it accepts instead of trusting the caller's `ms`: the
    /// descriptor promised a 60 second deadline that nothing enforced.
    #[tokio::test]
    async fn the_test_registry_is_explicit_and_bounds_the_sleep() {
        let dir = temp_dir("test-registry");
        let registry = crate::test_registry(&dir);
        let tool = registry
            .get("test.sleep")
            .expect("the probe is opt-in, not gone");
        let ctx = context(&dir, "operation:o1");
        let over = tool
            .prepare(&json!({"ms": 60_001}), &ctx)
            .expect_err("a sleep past the declared deadline is refused, not clamped");
        assert_eq!(over.class, ErrorClass::InvalidInput, "{over:?}");
        assert!(
            over.message.contains("60000"),
            "the refusal names the ceiling it applied: {}",
            over.message
        );
        tool.prepare(&json!({"ms": 60_000}), &ctx)
            .expect("the declared ceiling itself is usable");
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // the gate probe: a handoff, not a guessed duration
    // -----------------------------------------------------------------------

    /// The gate is a test tool like `test.sleep`, and it dials loopback only: the argument is
    /// a port, so a gate cannot be pointed at another machine, and a missing or impossible
    /// port is refused before anything is dialled.
    #[test]
    fn the_gate_probe_is_a_test_tool_that_needs_a_loopback_port() {
        let dir = temp_dir("gate-prepare");
        assert!(
            crate::registry(&dir).get("test.gate").is_none(),
            "test.gate is a test tool, not a production one"
        );
        let registry = crate::test_registry(&dir);
        let tool = registry
            .get("test.gate")
            .expect("the gate is opt-in, not gone");
        let ctx = context(&dir, "operation:gate");
        for refused in [
            json!({}),
            json!({"port": 0}),
            json!({"port": 65_536}),
            json!({"port": "8080"}),
        ] {
            let error = tool
                .prepare(&refused, &ctx)
                .expect_err("a gate without a loopback port is refused, not dialled");
            assert_eq!(
                error.class,
                ErrorClass::InvalidInput,
                "{refused} => {error:?}"
            );
        }
        tool.prepare(&json!({"port": 8080}), &ctx)
            .expect("a real port is usable");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The gate is an event handoff, not a sleep: the endpoint sees `armed` before the tool
    /// can return, the tool stays running while the endpoint holds the call, and it returns
    /// as soon as the endpoint writes. The `execution` arm of the first `select!` is the
    /// negative control — a gate that "waited" by returning immediately fails there.
    #[tokio::test]
    async fn the_gate_probe_returns_only_after_the_endpoint_releases_it() {
        use std::io::{BufRead, BufReader, Write};

        let dir = temp_dir("gate-release");
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("listen");
        let port = listener.local_addr().expect("addr").port();
        let (armed_tx, armed_rx) = std::sync::mpsc::channel::<String>();
        let (release_tx, release_rx) = std::sync::mpsc::channel::<()>();
        let endpoint = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().expect("accepted");
            let mut line = String::new();
            BufReader::new(stream.try_clone().expect("clone"))
                .read_line(&mut line)
                .expect("armed line");
            armed_tx
                .send(line.trim().to_string())
                .expect("report armed");
            release_rx.recv().expect("release");
            stream.write_all(b"go\n").expect("release write");
        });
        let armed = tokio::task::spawn_blocking(move || armed_rx.recv().expect("reported"));

        let tool = GateProbe::new();
        let ctx = context(&dir, "operation:gate-run");
        let prepared = tool
            .prepare(&json!({"port": port}), &ctx)
            .expect("prepared");
        // `BoxFut` is already pinned; `&mut` to it is a future, which is what the select
        // below polls beside the endpoint's `armed` report.
        let mut execution = tool.execute(&prepared, ctx, CancelToken::new());

        let announced = tokio::select! {
            armed = armed => armed.expect("joined the endpoint report"),
            finished = &mut execution => {
                panic!("the gate returned before its endpoint released it: {finished:?}")
            }
        };
        assert_eq!(
            announced, "armed",
            "the tool announces itself before it waits"
        );

        release_tx.send(()).expect("release the endpoint");
        let finished = execution.await;
        assert_eq!(finished.outcome, Outcome::Succeeded, "{finished:?}");
        endpoint.join().expect("endpoint thread");
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // B15: the exec description and the interpreter opt-in are one fact
    // -----------------------------------------------------------------------

    /// The description is what a model reads while it is still choosing. It said an
    /// interpreter is refused in an unattended run, full stop, while the host wires
    /// `--allow-interpreters` and the permission layer answers exactly that ask in advance
    /// (`exec_ask_answered`; the operator's execution tier answers the same ask, and
    /// `--exec-tier workspace` is that grant in its visible spelling). In a run where the
    /// operator granted it, the tool told
    /// the model the opposite of the policy it was about to be judged by.
    #[test]
    fn exec_run_description_matches_the_interpreter_opt_in() {
        let descriptor = ExecRun.descriptor();
        assert!(
            descriptor.description.contains("--allow-interpreters"),
            "the description must name the opt-in that makes an interpreter runnable: {}",
            descriptor.description
        );
        let parameters = serde_json::to_string(&descriptor.parameters).unwrap_or_default();
        assert!(
            parameters.contains("--allow-interpreters"),
            "the program parameter repeats the refusal, so it carries the exception too: \
             {parameters}"
        );
        // The opt-in answers the interpreter ask and nothing else, so the description must
        // not read as "the switch covers the rest of the guards".
        for still_denied in ["sensitive path", "still"] {
            assert!(
                descriptor.description.contains(still_denied),
                "the guards the switch does not answer are still described ({still_denied:?}): \
                 {}",
                descriptor.description
            );
        }
    }

    // -----------------------------------------------------------------------
    // B06: fs.read is a window a model can continue from
    // -----------------------------------------------------------------------

    /// `fs.read` answered with a prefix and stopped. A long log or source file therefore had
    /// no second half a model could ask for: the answer said the read was truncated without
    /// saying how to continue, and the only other copy of the tail was a side-effecting
    /// command the model would have had to re-run (B06). The window is addressable now —
    /// in **lines**, the unit the answer itself is numbered in — and the pointer it returns is
    /// a call the model can make as written.
    #[tokio::test]
    async fn fs_read_pages_a_long_file_through_the_pointer_it_returns() {
        let dir = temp_dir("read-window");
        let file = dir.join("long.txt");
        let mut body = String::new();
        // 800 lines of 210 bytes: 168 000 bytes, comfortably over the character ceiling (24 000)
        // and the token one (~42 000 estimated), so the default window (as many lines as fit)
        // cannot be the whole file.
        for index in 0..800 {
            body.push_str(&format!("line {index:03} {}\n", "x".repeat(199)));
        }
        std::fs::write(&file, &body).expect("fixture");
        let total = std::fs::metadata(&file).expect("metadata").len();
        let ctx = context(&dir, "operation:o1");
        let tool = FsRead::default();

        let first = tool
            .prepare(&json!({"path": normalized(&file)}), &ctx)
            .expect("prepare");
        let execution = tool.execute(&first, ctx.clone(), CancelToken::new()).await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(execution.truncated, "the rest of the file is still unread");
        let details = execution.details.clone().expect("the window is described");
        assert_eq!(details["startLine"], json!(1), "{details}");
        assert_eq!(details["totalBytes"], json!(total), "{details}");
        assert_eq!(details["totalLines"], json!(800), "{details}");
        assert_eq!(details["eof"], json!(false), "{details}");
        let first_end = details["endLine"]
            .as_u64()
            .expect("the answer names its last line");
        let carried = details["linesReturned"]
            .as_u64()
            .expect("the answer says how many lines it carries");
        assert_eq!(
            carried, first_end,
            "800 one-digit-prefixed lines: {details}"
        );
        let mut start = details["nextStartLine"]
            .as_u64()
            .expect("the answer carries the next line to start at");
        assert_eq!(start, first_end + 1, "the continuation is the next line");
        assert_eq!(
            details["continuation"]["arguments"]["startLine"].as_u64(),
            Some(start),
            "the continuation is a call, not a hint: {details}"
        );

        // Every line the answer carries is numbered with its own real number, and the text
        // behind the arrow is that line of the file — verbatim.
        let text = String::from_utf8(execution.output.clone().expect("text")).expect("utf8");
        let mut seen = 0u64;
        for line in text.split('\n') {
            seen += 1;
            let (number, content) = line
                .split_once('\u{2192}')
                .unwrap_or_else(|| panic!("every line carries its number: {line:?}"));
            assert_eq!(number.parse::<u64>().expect("a number"), seen, "{line:?}");
            assert_eq!(
                content,
                format!("line {:03} {}", seen - 1, "x".repeat(199)),
                "the text is the file's own line {seen}"
            );
        }
        assert_eq!(
            seen, carried,
            "the answer carries exactly what it says it does"
        );

        let mut pages = 1u32;
        let mut assembled = seen;
        loop {
            let prepared = tool
                .prepare(
                    &json!({"path": normalized(&file), "startLine": start}),
                    &ctx,
                )
                .expect("prepare the next page");
            let page = tool
                .execute(&prepared, ctx.clone(), CancelToken::new())
                .await;
            assert_eq!(page.outcome, Outcome::Succeeded, "{page:?}");
            pages += 1;
            let details = page.details.clone().expect("details");
            let text = String::from_utf8(page.output.clone().expect("text")).expect("utf8");
            for line in text.split('\n') {
                let (number, _) = line
                    .split_once('\u{2192}')
                    .unwrap_or_else(|| panic!("every line carries its number: {line:?}"));
                assert_eq!(
                    number.parse::<u64>().expect("a number"),
                    assembled + 1,
                    "the pages are contiguous: no line is dropped and none is read twice"
                );
                assembled += 1;
            }
            if details["eof"] == json!(true) {
                assert_eq!(details["nextStartLine"], json!(null), "{details}");
                assert!(!page.truncated, "{details}");
                break;
            }
            let next = details["nextStartLine"].as_u64().expect("a next line");
            assert!(next > start, "the pointer must advance: {details}");
            assert_eq!(next, assembled + 1, "and it must name the next unread line");
            start = next;
            assert!(pages < 200, "the pointer must reach the end");
        }
        assert_eq!(assembled, 800, "the pages together are the whole file");
        assert!(
            pages > 1,
            "no single answer can hold {total} bytes of numbered lines"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A cut may not split a UTF-8 character: the answer ends on a character boundary, so no
    /// replacement character is invented and no bytes are lost inside a character.
    ///
    /// The cut that can hit this is the one inside a single line longer than every ceiling the
    /// answer has — a byte window used to be able to do the same to any line, and the property it
    /// protected is the same one, which is why the test kept its shape and changed its unit.
    #[tokio::test]
    async fn a_cut_inside_a_long_line_ends_on_a_character_boundary() {
        let dir = temp_dir("read-boundary");
        let file = dir.join("hanzi.txt");
        // One line, all CJK: 30 000 characters bill 150 006 bytes under the shared estimate,
        // ~37 502 estimated tokens — over the token ceiling (12 000), which is the one that
        // arrives first — and every character boundary is three bytes apart.
        std::fs::write(&file, "中".repeat(30_000)).expect("fixture");
        let ctx = context(&dir, "operation:o1");
        let tool = FsRead::default();

        let prepared = tool
            .prepare(&json!({"path": normalized(&file)}), &ctx)
            .expect("prepare");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(
            execution.truncated,
            "the line was longer than the ceilings: {}",
            execution.summary
        );
        let details = execution.details.clone().expect("details");
        assert_eq!(details["lineCut"], json!(true), "{details}");
        let text = String::from_utf8(execution.output.clone().expect("text"))
            .expect("a boundary-trimmed answer is valid UTF-8");
        assert!(
            !text.contains('\u{fffd}'),
            "no replacement character is invented: {}",
            text.chars().count()
        );
        let content = text
            .strip_prefix("1\u{2192}")
            .unwrap_or_else(|| panic!("the line is numbered: {text:.20}"));
        assert_eq!(
            content.len() % 3,
            0,
            "the cut is a whole number of three-byte characters"
        );
        assert_eq!(
            content,
            "中".repeat(content.len() / 3),
            "nothing but the file's own characters"
        );
        assert!(
            execution.output.as_deref().map(<[u8]>::len).unwrap_or(0)
                <= DEFAULT_READ_LIMIT as usize,
            "the cut stays inside the declared budget: {:?}",
            execution.output.as_ref().map(Vec::len)
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A window the tool cannot honour is refused where nothing has been read, instead of
    /// being repaired into a different answer than the one that was asked for.
    #[test]
    fn fs_read_refuses_a_window_it_cannot_honour() {
        let dir = temp_dir("read-window-refuse");
        let file = dir.join("note.txt");
        std::fs::write(&file, "hello").expect("fixture");
        let ctx = context(&dir, "operation:o1");
        for arguments in [
            // The byte window is not a second dialect of the same request: it is refused, and
            // the refusal names the line-addressed arguments instead.
            json!({"path": normalized(&file), "limit": 1}),
            json!({"path": normalized(&file), "offset": 0}),
            json!({"path": normalized(&file), "offset": 0, "limit": 4}),
            // Lines are counted from 1, and a window of no lines has nothing to continue from.
            json!({"path": normalized(&file), "startLine": 0}),
            json!({"path": normalized(&file), "lineCount": 0}),
            // A shape the schema forbids is a refusal, not a silent repair.
            json!({"path": normalized(&file), "startLine": -1}),
            json!({"path": normalized(&file), "startLine": 1.5}),
            json!({"path": normalized(&file), "startLine": "10"}),
            json!({"path": normalized(&file), "lineCount": -2}),
            json!({"path": normalized(&file), "lineCount": 2.5}),
            json!({"path": normalized(&file), "lineCount": "4"}),
        ] {
            let error = FsRead::default()
                .prepare(&arguments, &ctx)
                .expect_err(&format!("{arguments} must be refused"));
            assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
        }
        // The refusal of the retired spelling points at the live one, which is the difference
        // between "refused" and "refused and correctable".
        let error = FsRead::default()
            .prepare(&json!({"path": normalized(&file), "offset": 0}), &ctx)
            .expect_err("a byte offset is not an argument");
        assert!(
            error.message.contains("startLine") && error.message.contains("lineCount"),
            "the refusal names the arguments to use instead: {}",
            error.message
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A `startLine` past the end is a legal request — a caller may hold a stale pointer after
    /// the file shrank — so it answers with an empty, complete window whose sentence says how
    /// many lines the file actually has, instead of an error a model would retry.
    #[tokio::test]
    async fn fs_read_past_the_end_is_an_empty_complete_window() {
        let dir = temp_dir("read-past-end");
        let file = dir.join("note.txt");
        std::fs::write(&file, "hello").expect("fixture");
        let ctx = context(&dir, "operation:o1");
        let prepared = FsRead::default()
            .prepare(&json!({"path": normalized(&file), "startLine": 500}), &ctx)
            .expect("prepare");
        let execution = FsRead::default()
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(
            execution.output.is_none(),
            "a window with no line in it hands over nothing: {:?}",
            execution.output
        );
        assert!(
            execution.summary.contains("past its end") && execution.summary.contains("1 line"),
            "the answer says where the request landed and where the file ends: {}",
            execution.summary
        );
        assert!(!execution.truncated);
        let details = execution.details.clone().expect("details");
        assert_eq!(details["eof"], json!(true));
        assert_eq!(details["linesReturned"], json!(0));
        assert_eq!(details["totalLines"], json!(1), "{details}");
        assert_eq!(details["nextStartLine"], json!(null), "{details}");
        assert_eq!(details["totalBytes"], json!(5));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The token estimate has one source: the shared `pet_kernel::token_estimate` arithmetic
    /// the context window charges, with neither crate keeping a private copy of the rate.
    #[test]
    fn the_token_estimate_is_shared_with_the_context_layer() {
        use pet_kernel::token_estimate;

        assert_eq!(
            BYTES_PER_TOKEN, 4,
            "the shared estimate bills ASCII at four bytes per token"
        );
        assert_eq!(
            token_estimate::WIDE_CHAR_BYTES,
            5,
            "the shared estimate bills every non-ASCII character at five bytes' worth of a token"
        );
        assert_eq!(
            DELIVERED_TOOL_TEXT_CHARS, 24_000,
            "contracts/context.md §7.4 states 24 000 characters of one delivered tool result"
        );
        assert_eq!(
            token_estimate::estimate_tokens("中"),
            2,
            "one three-byte CJK character bills five bytes, which rounds up to two tokens"
        );
        assert_eq!(
            estimate_tokens_of_answer_usage("中"),
            token_estimate::estimate_tokens("中"),
            "the answer's tokens and the context layer's estimate are the same function"
        );

        // The declarations must depend on the shared layer, not carry a third copy of the rate.
        let own = crate_file("pet-tools", "src/lib.rs");
        let declarations = &own[..own
            .find("\nmod tests")
            .expect("this file has a declaration half and a test module")];
        assert!(
            declarations.contains("pet_kernel::token_estimate"),
            "pet-tools must name the shared estimator it uses"
        );
        assert!(
            !declarations.contains("const BYTES_PER_ESTIMATED_TOKEN")
                && !declarations.contains("fn estimate_tokens("),
            "pet-tools must not keep a private copy of the token rate or estimator"
        );
        let context = crate_file("pet-context", "src/lib.rs");
        assert!(
            context.contains("pet_kernel::token_estimate"),
            "pet-context must re-export the shared estimator rather than define its own"
        );
    }

    fn estimate_tokens_of_answer_usage(text: &str) -> u64 {
        AnswerUsage {
            chars: text.chars().count() as u64,
            bytes: text.len() as u64,
            billed: billed_bytes_of(text),
        }
        .tokens()
    }

    fn crate_file(crate_dir: &str, relative: &str) -> String {
        let path = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .expect("the crates directory")
            .join(crate_dir)
            .join(relative);
        std::fs::read_to_string(&path)
            .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()))
    }

    // -----------------------------------------------------------------------
    // W8/P3: a picture read through a window is still a picture
    // -----------------------------------------------------------------------

    /// A real 32×32 PNG, 1057 bytes — larger than the windows below on purpose: the window has
    /// to be a *partial* one for the question "what did the tool hand over" to be about
    /// anything.
    const PLATE_PNG_HEX: &str = concat!(
        "89504e470d0a1a0a0000000d4948445200000020000000200802000000fc18eda3000003e849444154789cadd685",
        "5255510085e18d80b4344848374a085212d28d84944183744ba774374a282a2ddd12d2a594744819b4a020208df7",
        "05eecc9933f715d6fcdfcc020000741cc2ab24743834b7f059c4096fa992083d2497b2b9aee445a31541f7309dd1",
        "3c9fc5be96fd591757c0d8ad886f7c897f04322e85de5d132db9215e7b53eae35d995e15f91143a5196bd56f9e1a",
        "9be15a7fd31e9ce5e963d63cbcd6f98472147ccbb5fc59eabe5617b2d99abcddf7f6cf97cabfb36d87df878fb716",
        "cef67f5d9e9f5eb98a8b4948857d9d038f51f81a9702b1802e99b805a5bc1bb5c6f31bfa490c266f986d2ad85c5b",
        "397d876e86cef3c66ddd4e3fb99383235274fd6e15bb649310e854f8dc737fb6df607dc0f4dfb0edd55137f2093f",
        "96e93081b9789985175acb6f4c7e143bad56076c34c7fdeacefe3d54b237d574b0f4e9687de67477ede2e4100d1d",
        "13039f0c8b9c1997ee3601bb34119f26a9a831858c2395aa3fed8358fa2759207783b7604fb2f854bd14e3710581",
        "5d35854f1d7dd4078e97cdfc85ad62f51db23ddd6a137dba3f3e1bed0d3d45fbe24c34ee4d3ff59c673646623e55",
        "6de9d5a3ef05b62b15deeb1f22b73a5eec7c2ed81dafdb9feffeb7327eb2f3fdfcdf2e627f101a9b1a91961bfdba",
        "3aaeb023b1f24b4ae3527ae74ec6c079f6047ece02cdbb55aefcdfa245474a2568fae5b85655a4cf6a69431b5853",
        "9a78de7d14ae6abfd7dea53cd2abbdf8e9d1f6a0c5d98803de9807f56420e74ca4c8d724c5c54c3dc4fec092f7d8",
        "5a04db4e9ad25185cd45e78efb63394f4b1d1f47337f4f97a0a0a090a884f0e4d7515965b1792d096503c9f57369",
        "6d1b2ffb8fb246b15ecf51bcfdc19af74bb0f040f6fd85761996692591730d55603d537c23f7ab16c1d2368966c4",
        "fe4061cc48f9ab83da4fbffbdb31da8799ba97c506d81f1e11f719514f9932af58dcdc7f7a07dd5692c44191d159",
        "93cfcd50cac34cc3dbee899fbb7da0bfeff3f0e8b0848cc89745316f1be2dff726d54ca6b6fc7cd1f33773f8caab",
        "69e237cb0c88fd01ecfe4c1896cd397f5bddbeb0b94b602f47eba4ceedaa27f6cc58d9cbdac0d7e569808f477048",
        "18627f00bb3fe92e79b9c1078a93e62a8baeea6bc19a7f12758e73f4ae941be27d7c4c36687ce3ab19db26627f00",
        "bb3f26abf7ac4e8d1c5efddcc1d33cd1abfc290782d918c2f9a462e54c120dfcf7daefc97eba8fd81fc0ee0fa27f",
        "00bb3f88fe01ecfe20fa07b0fb83e81fc0ee0fa27f00bb3f88fe01ecfe20fa07b0fb83e81fc0ee0fa27f00bb3f88",
        "fe01ecfe20fa07b0fb83e81fc0ee0fa27f00bb3f88fe01aafe0f32ff0055ff07997f80aaff83cc3f40d5ff41e61f",
        "a0eaff20f30f50f57f90f907a8fa3fc8fc0354fd1f64feff038e88ff4c8181700e0000000049454e44ae426082",
    );

    fn plate_png() -> Vec<u8> {
        (0..PLATE_PNG_HEX.len() / 2)
            .map(|index| {
                u8::from_str_radix(&PLATE_PNG_HEX[index * 2..index * 2 + 2], 16).expect("hex")
            })
            .collect()
    }

    /// A line window is a **text** window. Over a picture it used to switch the answer to raw
    /// binary — no image part, no statement that the picture was not sent — so a model that
    /// asked for 200 bytes "to protect its context" lost the picture entirely and had to
    /// decode PNG bytes itself (T07-S1/S3/U1). The window must never change what the file
    /// is: a picture is the answer, whole, or the answer says it was not sent.
    #[tokio::test]
    async fn a_window_over_a_picture_still_answers_with_the_picture() {
        let dir = temp_dir("read-image-window");
        let file = dir.join("plate.png");
        let png = plate_png();
        std::fs::write(&file, &png).expect("fixture");
        let ctx = context(&dir, "operation:o1");
        let prepared = FsRead::default()
            .prepare(&json!({"path": normalized(&file), "lineCount": 1}), &ctx)
            .expect("prepare");

        let execution = FsRead::default()
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(
            execution.output.is_none(),
            "a picture's bytes must not be handed over as text: {:?}",
            execution.output.as_ref().map(Vec::len)
        );
        let details = execution.details.clone().expect("the answer is described");
        let media = details[TOOL_MEDIA_KEY]
            .as_array()
            .unwrap_or_else(|| panic!("a picture read must record a media fact: {details}"));
        assert_eq!(media.len(), 1, "{details}");
        assert_eq!(media[0]["mime"], json!("image/png"), "{details}");
        assert_eq!(media[0]["bytes"], json!(png.len() as u64), "{details}");
        assert_eq!(media[0]["sha256"], json!(sha256_digest(&png)), "{details}");
        assert_eq!(
            media[0]["visionBasis"],
            json!(VISION_BASIS_NATIVE),
            "the bytes a picture carries can travel as an image part: {details}"
        );
        assert!(
            media[0]["dataBase64"].is_string(),
            "the fact carries the bytes an image part needs: {details}"
        );
        assert_eq!(
            details["bytesRead"],
            json!(png.len() as u64),
            "the whole picture, not the one-line slice: {details}"
        );
        assert_eq!(details["eof"], json!(true), "{details}");
        assert!(
            execution.summary.contains("picture"),
            "the model is told it is a picture: {}",
            execution.summary
        );
        assert!(
            execution.summary.contains("window"),
            "and that `lineCount` was not applied to it, instead of an undocumented rule: {}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The same for a window that starts past the beginning: `startLine` is an address in text,
    /// and line 900 of a PNG is neither the picture nor text.
    #[tokio::test]
    async fn a_later_window_over_a_picture_still_answers_with_the_picture() {
        let dir = temp_dir("read-image-later-window");
        let file = dir.join("plate.png");
        let png = plate_png();
        std::fs::write(&file, &png).expect("fixture");
        let ctx = context(&dir, "operation:o1");
        let prepared = FsRead::default()
            .prepare(
                &json!({"path": normalized(&file), "startLine": 900, "lineCount": 3}),
                &ctx,
            )
            .expect("prepare");

        let execution = FsRead::default()
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(execution.output.is_none(), "{execution:?}");
        let details = execution.details.clone().expect("details");
        let media = details[TOOL_MEDIA_KEY]
            .as_array()
            .unwrap_or_else(|| panic!("a picture read must record a media fact: {details}"));
        assert_eq!(media[0]["bytes"], json!(png.len() as u64), "{details}");
        assert_eq!(
            media[0]["visionBasis"],
            json!(VISION_BASIS_NATIVE),
            "{details}"
        );
        assert_eq!(details["bytesRead"], json!(png.len() as u64), "{details}");

        // A line at (and past) the end is a legal request for a text file — a stale pointer —
        // and for a picture it must still be the picture, not an empty answer that reads as
        // "the file has no content".
        for past_end in [png.len() as u64, png.len() as u64 + 500] {
            let prepared = FsRead::default()
                .prepare(
                    &json!({"path": normalized(&file), "startLine": past_end, "lineCount": 3}),
                    &ctx,
                )
                .expect("prepare");
            let at_end = FsRead::default()
                .execute(&prepared, ctx.clone(), CancelToken::new())
                .await;
            assert_eq!(at_end.outcome, Outcome::Succeeded, "{at_end:?}");
            assert!(at_end.output.is_none(), "{at_end:?}");
            let media = at_end.details.clone().expect("details")[TOOL_MEDIA_KEY]
                .as_array()
                .cloned()
                .unwrap_or_default();
            assert_eq!(
                media.first().map(|fact| fact["bytes"].clone()),
                Some(json!(png.len() as u64)),
                "startLine {past_end} answers with the whole picture: {media:?}"
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }
    /// says no image part can carry it, the reason names the limit, and no bytes are handed
    /// over as text. The file is sparse — its first bytes are a PNG's and its length is the
    /// only thing that matters here.
    #[tokio::test]
    async fn a_picture_too_large_for_the_wire_says_so_instead_of_dumping_bytes() {
        let dir = temp_dir("read-image-too-big");
        let file = dir.join("huge.png");
        let limit: u64 = 10 * 1024 * 1024;
        {
            use std::io::Write;
            let mut handle = std::fs::File::create(&file).expect("fixture");
            handle
                .write_all(&[0x89, b'P', b'N', b'G', 0x0d, 0x0a, 0x1a, 0x0a])
                .expect("magic");
            handle.set_len(limit + 1).expect("sparse length");
        }
        let ctx = context(&dir, "operation:o1");
        let prepared = FsRead::default()
            .prepare(&json!({"path": normalized(&file), "lineCount": 1}), &ctx)
            .expect("prepare");

        let execution = FsRead::default()
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(
            execution.output.is_none(),
            "the bytes of an over-budget picture are not text either: {:?}",
            execution.output.as_ref().map(Vec::len)
        );
        let details = execution.details.clone().expect("details");
        let media = details[TOOL_MEDIA_KEY]
            .as_array()
            .unwrap_or_else(|| panic!("the refusal is a media fact: {details}"));
        assert_eq!(media[0]["kind"], json!("image"), "{details}");
        assert_eq!(
            media[0]["visionBasis"],
            json!(VISION_BASIS_NONE),
            "nothing visual can travel for this file: {details}"
        );
        assert!(
            media[0].get("dataBase64").is_none(),
            "and no bytes are offered as if they could: {details}"
        );
        let reason = media[0]["reason"]
            .as_str()
            .unwrap_or_else(|| panic!("the fact says why: {details}"));
        assert!(
            reason.contains(&limit.to_string()),
            "the reason names the limit that was exceeded: {reason}"
        );
        assert!(
            execution.summary.contains("not sent") || execution.summary.contains("was not sent"),
            "the answer tells the model the picture was not sent: {}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // W19 / P0-1: a screenshot's real size, not just its byte count
    // -----------------------------------------------------------------------

    /// A PNG header that claims `width`×`height`, with a body of `body` zero bytes.
    ///
    /// The shape this lane was missing: a 4K or dual-screen screenshot is *under* the 10 MiB
    /// byte ceiling and far past what a vision endpoint accepts, so a byte-only budget let it
    /// through whole.
    fn png_screenshot(width: u32, height: u32, body: usize) -> Vec<u8> {
        let mut bytes = vec![0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A];
        bytes.extend_from_slice(&[0, 0, 0, 13]);
        bytes.extend_from_slice(b"IHDR");
        bytes.extend_from_slice(&width.to_be_bytes());
        bytes.extend_from_slice(&height.to_be_bytes());
        bytes.extend_from_slice(&[8, 6, 0, 0, 0]);
        bytes.resize(body.max(bytes.len()), 0u8);
        bytes
    }

    #[tokio::test]
    async fn a_screenshot_past_the_edge_budget_is_refused_with_the_target_size() {
        let dir = temp_dir("read-image-edges");
        let file = dir.join("shot.png");
        // 8000×8000 and 3 MiB on disk: the picture is real, and it fits under the byte ceiling.
        std::fs::write(&file, png_screenshot(8000, 8000, 3 * 1024 * 1024)).expect("fixture");
        let ctx = context(&dir, "operation:o1");
        let prepared = FsRead::default()
            .prepare(&json!({"path": normalized(&file)}), &ctx)
            .expect("prepare");
        let execution = FsRead::default()
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let details = execution.details.clone().expect("details");
        let media = details[TOOL_MEDIA_KEY]
            .as_array()
            .unwrap_or_else(|| panic!("the answer is a media fact: {details}"));
        assert_eq!(media[0]["kind"], json!("image"), "{details}");
        assert!(
            media[0].get("dataBase64").is_none(),
            "8000x8000 must not travel whole just because it is under 10 MiB: {details}"
        );
        assert_eq!(
            media[0]["visionBasis"],
            json!(VISION_BASIS_NONE),
            "nothing visual can travel for this file: {details}"
        );
        let reason = media[0]["reason"]
            .as_str()
            .unwrap_or_else(|| panic!("the refusal says why: {details}"));
        assert!(
            reason.contains("2048"),
            "the reason must name the edge ceiling it was measured against: {reason}"
        );
        assert!(
            reason.contains("8000"),
            "the reason must say what the picture actually is: {reason}"
        );
        assert_eq!(details["dimensions"]["width"], json!(8000), "{details}");
        assert_eq!(details["dimensions"]["height"], json!(8000), "{details}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn a_screenshot_inside_the_budget_is_still_sent_whole() {
        let dir = temp_dir("read-image-fits");
        let file = dir.join("shot.png");
        std::fs::write(&file, png_screenshot(1920, 1080, 64 * 1024)).expect("fixture");
        let ctx = context(&dir, "operation:o1");
        let prepared = FsRead::default()
            .prepare(&json!({"path": normalized(&file)}), &ctx)
            .expect("prepare");
        let execution = FsRead::default()
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let details = execution.details.clone().expect("details");
        let media = details[TOOL_MEDIA_KEY]
            .as_array()
            .unwrap_or_else(|| panic!("the answer is a media fact: {details}"));
        assert!(
            media[0]["dataBase64"]
                .as_str()
                .is_some_and(|text| !text.is_empty()),
            "a 1920x1080 screenshot is exactly what this tool is for: {details}"
        );
        assert_eq!(
            media[0]["visionBasis"],
            json!(VISION_BASIS_NATIVE),
            "{details}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // W21 / IMG-SCALE: a picture past the edge budget is *scaled*, not refused
    // -----------------------------------------------------------------------

    /// A PNG of `image`, encoded the fast way.
    ///
    /// Fixture cost, not product behaviour: an 8000×8000 image through the adaptive filter
    /// takes most of a minute in a debug build, and a test that slow stops being run.
    fn png_bytes(image: image::DynamicImage) -> Vec<u8> {
        use image::codecs::png::{CompressionType, FilterType, PngEncoder};
        use image::ImageEncoder;
        let mut encoded = Vec::new();
        PngEncoder::new_with_quality(&mut encoded, CompressionType::Default, FilterType::Sub)
            .write_image(
                image.as_bytes(),
                image.width(),
                image.height(),
                image.color().into(),
            )
            .expect("encode fixture");
        encoded
    }

    /// A real `width`×`height` PNG: bytes a decoder actually decodes.
    ///
    /// [`png_screenshot`] is a header with zeros behind it — the right fixture for "the
    /// header alone is enough to refuse", and useless for "the picture is scaled", because
    /// nothing can scale bytes no decoder accepts. This one is the same shape a 4K or
    /// dual-screen screenshot has and the byte ceiling never saw: a real image whose longest
    /// edge is far past what an endpoint takes.
    fn real_png(width: u32, height: u32) -> Vec<u8> {
        let mut image = image::RgbImage::new(width, height);
        for (x, y, pixel) in image.enumerate_pixels_mut() {
            // A screenshot's content: bands of colour that change down the page, with a slow
            // ramp across it. Real content (not a flat fill, not noise), and the ramp is what
            // keeps a fast encoder's output a few megabytes rather than tens.
            let band = ((y / 61) ^ (x / 512)) as u8;
            *pixel = image::Rgb([
                band.wrapping_mul(37),
                ((y % 251) as u8).wrapping_add(band),
                (x % 256) as u8 ^ band,
            ]);
        }
        png_bytes(image::DynamicImage::ImageRgb8(image))
    }

    /// Base64 back to bytes, so the wire copy can be measured as bytes rather than trusted
    /// as a string. Deliberately not `pet_kernel::base64`: a decoder that shares code with
    /// the encoder proves the encoder agrees with itself.
    fn from_base64(text: &str) -> Vec<u8> {
        let mut out = Vec::with_capacity(text.len() / 4 * 3);
        let mut accumulator = 0u32;
        let mut bits = 0u32;
        for byte in text.bytes() {
            let value = match byte {
                b'A'..=b'Z' => byte - b'A',
                b'a'..=b'z' => byte - b'a' + 26,
                b'0'..=b'9' => byte - b'0' + 52,
                b'+' => 62,
                b'/' => 63,
                _ => continue,
            };
            accumulator = (accumulator << 6) | u32::from(value);
            bits += 6;
            if bits >= 8 {
                bits -= 8;
                out.push((accumulator >> bits) as u8);
                accumulator &= (1 << bits) - 1;
            }
        }
        out
    }

    /// The machine criterion of this lane: an 8000×8000 PNG that fits under the byte ceiling
    /// must arrive on the wire with a long edge of at most 2048 — either scaled, or refused
    /// with a reason that names the target size. The one thing it may not do is travel whole,
    /// which is what a byte-only budget did.
    #[tokio::test]
    async fn an_eight_thousand_pixel_screenshot_reaches_the_wire_within_the_edge_budget() {
        let dir = temp_dir("read-image-scale");
        let file = dir.join("shot.png");
        let png = real_png(8000, 8000);
        std::fs::write(&file, &png).expect("fixture");
        assert!(
            png.len() as u64 <= pet_kernel::media::MAX_PICTURE_BYTES,
            "the fixture is the shape this lane is about: under the byte ceiling ({} byte(s))",
            png.len()
        );
        let ctx = context(&dir, "operation:o1");
        let prepared = FsRead::default()
            .prepare(&json!({"path": normalized(&file)}), &ctx)
            .expect("prepare");
        let execution = FsRead::default()
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let details = execution.details.clone().expect("details");
        let media = details[TOOL_MEDIA_KEY]
            .as_array()
            .unwrap_or_else(|| panic!("the answer is a media fact: {details}"));
        assert_eq!(media[0]["kind"], json!("image"), "{details}");

        let sent = media[0]["dataBase64"]
            .as_str()
            .unwrap_or_else(|| panic!("an 8000×8000 PNG a decoder accepts can be scaled, so refusing it is the bug this lane exists for: {details}"));
        let bytes = from_base64(sent);
        let (width, height) = pet_kernel::media::image_dimensions(&bytes)
            .unwrap_or_else(|| panic!("the wire copy is an image: {}", media[0]));
        assert!(
            width <= pet_kernel::media::MAX_IMAGE_EDGE
                && height <= pet_kernel::media::MAX_IMAGE_EDGE,
            "the wire copy is {width}×{height}, past the {} edge budget: {}",
            pet_kernel::media::MAX_IMAGE_EDGE,
            media[0]
        );
        assert_eq!(
            media[0]["visionBasis"],
            json!(VISION_BASIS_NATIVE),
            "the copy is a real image part: {details}"
        );
        // The file's own facts and the copy's are both recorded, and they differ: that
        // difference is the whole point of recording two digests.
        assert_eq!(media[0]["sha256"], json!(sha256_digest(&png)), "{details}");
        assert_eq!(
            media[0]["wireSha256"],
            json!(sha256_digest(&bytes)),
            "the wire digest is the copy's, not the file's: {details}"
        );
        assert_ne!(
            media[0]["wireSha256"], media[0]["sha256"],
            "a scaled copy is not the original: {details}"
        );
        assert_eq!(media[0]["bytes"], json!(png.len() as u64), "{details}");
        assert_eq!(
            media[0]["wireBytes"],
            json!(bytes.len() as u64),
            "{details}"
        );
        // The re-encode block says what the copy is, in the record and not only in a
        // sentence: 8000×8000 in, an edge-budget copy out, and the quality step that made it
        // lossy when one was taken.
        let record = &media[0]["reencode"];
        assert_eq!(record["sourceWidth"], json!(8000), "{details}");
        assert_eq!(record["sourceHeight"], json!(8000), "{details}");
        assert_eq!(record["sourceMime"], json!("image/png"), "{details}");
        assert_eq!(record["sentWidth"], json!(width), "{details}");
        assert_eq!(record["sentHeight"], json!(height), "{details}");
        assert_eq!(record["sourceBytes"], json!(png.len() as u64), "{details}");
        assert_eq!(
            record["sourceSha256"],
            json!(sha256_digest(&png)),
            "{details}"
        );
        // And the model is told what it received, in its own words, not only in a field.
        assert!(
            execution.summary.contains("2048") && execution.summary.contains("re-encoded"),
            "the answer states the copy's size and that it is a re-encode: {}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The preservation half of the same rule: a picture that already fits is not touched.
    ///
    /// Re-encoding what fits would cost quality on every screenshot for no reason, and a
    /// transparent screenshot would come back with a white background.
    #[tokio::test]
    async fn a_picture_inside_every_budget_is_sent_byte_for_byte() {
        let dir = temp_dir("read-image-untouched");
        let file = dir.join("plate.png");
        let png = real_png(640, 480);
        std::fs::write(&file, &png).expect("fixture");
        let ctx = context(&dir, "operation:o1");
        let prepared = FsRead::default()
            .prepare(&json!({"path": normalized(&file)}), &ctx)
            .expect("prepare");
        let execution = FsRead::default()
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        let details = execution.details.clone().expect("details");
        let media = details[TOOL_MEDIA_KEY]
            .as_array()
            .unwrap_or_else(|| panic!("the answer is a media fact: {details}"));
        let data = media[0]["dataBase64"]
            .as_str()
            .unwrap_or_else(|| panic!("a 640×480 picture travels: {details}"));
        assert_eq!(
            from_base64(data),
            png,
            "a picture inside every budget is never re-encoded: {details}"
        );
        assert_eq!(media[0]["mime"], json!("image/png"), "{details}");
        assert_eq!(media[0]["sha256"], json!(sha256_digest(&png)), "{details}");
        assert_eq!(media[0]["wireSha256"], media[0]["sha256"], "{details}");
        assert!(
            media[0].get("reencode").is_none(),
            "nothing was re-encoded, and the record says so by saying nothing: {details}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // A06: the branch's own record, read back in pages
    // -----------------------------------------------------------------------

    /// A stand-in for the host's log: the records of one branch, paged exactly as a store
    /// would page them, and every query it was asked, so a test can prove what the tool
    /// passed down instead of trusting it.
    struct FakeLog {
        records: Vec<RecallRecord>,
        output: Vec<u8>,
        queries: std::sync::Mutex<Vec<RecallQuery>>,
        scopes: std::sync::Mutex<Vec<RecallScope>>,
        /// Set to make the source answer as a *different* branch — the case the tool has to
        /// refuse even though the source is willing.
        foreign: Option<(String, String)>,
    }

    impl FakeLog {
        fn new(records: Vec<RecallRecord>, output: Vec<u8>) -> Arc<FakeLog> {
            Arc::new(FakeLog {
                records,
                output,
                queries: std::sync::Mutex::new(Vec::new()),
                scopes: std::sync::Mutex::new(Vec::new()),
                foreign: None,
            })
        }

        fn queries(&self) -> Vec<RecallQuery> {
            self.queries.lock().expect("queries").clone()
        }
    }

    impl RecallSource for FakeLog {
        fn recall(
            &self,
            scope: &RecallScope,
            query: &RecallQuery,
        ) -> Result<RecallAnswer, RecallFault> {
            self.queries.lock().expect("queries").push(query.clone());
            self.scopes.lock().expect("scopes").push(scope.clone());
            let relabel = |mut record: RecallRecord| {
                if let Some((session, branch)) = &self.foreign {
                    record.session_id = session.clone();
                    record.branch_id = branch.clone();
                }
                record
            };
            let page = |from: usize, limit: u64| {
                let start = from.min(self.records.len());
                let end = (start + limit as usize).min(self.records.len());
                let records: Vec<RecallRecord> = self.records[start..end]
                    .iter()
                    .cloned()
                    .map(&relabel)
                    .collect();
                RecallAnswer::Records {
                    records,
                    next: if end < self.records.len() {
                        Some(format!("cursor:{end}"))
                    } else {
                        None
                    },
                    total: Some(self.records.len() as u64),
                }
            };
            match query {
                RecallQuery::Id(id) => {
                    let found = self
                        .records
                        .iter()
                        .find(|record| &record.event_id == id)
                        .cloned()
                        .map(&relabel);
                    match found {
                        Some(record) => Ok(RecallAnswer::Records {
                            records: vec![record],
                            next: None,
                            total: Some(1),
                        }),
                        None => Err(RecallFault::not_found(format!("no record with id {id}"))),
                    }
                }
                RecallQuery::Sequence(sequence) => {
                    let found = self
                        .records
                        .iter()
                        .find(|record| record.sequence == *sequence)
                        .cloned()
                        .map(&relabel);
                    match found {
                        Some(record) => Ok(RecallAnswer::Records {
                            records: vec![record],
                            next: None,
                            total: Some(1),
                        }),
                        None => Err(RecallFault::not_found(format!(
                            "no record at sequence {sequence}"
                        ))),
                    }
                }
                RecallQuery::Range { from, limit, .. } => {
                    Ok(page(from.saturating_sub(1) as usize, *limit))
                }
                RecallQuery::Page { cursor, limit } => {
                    let from = cursor
                        .strip_prefix("cursor:")
                        .and_then(|value| value.parse::<usize>().ok())
                        .ok_or_else(|| RecallFault::invalid("unknown cursor"))?;
                    Ok(page(from, *limit))
                }
                RecallQuery::Output {
                    offset, max_bytes, ..
                } => {
                    let total = self.output.len() as u64;
                    let start = (*offset).min(total) as usize;
                    let end = (start as u64 + max_bytes).min(total) as usize;
                    Ok(RecallAnswer::Output {
                        bytes: self.output[start..end].to_vec(),
                        total_bytes: total,
                        offset: start as u64,
                    })
                }
            }
        }
    }

    fn record(sequence: u64, category: &str, summary: &str) -> RecallRecord {
        RecallRecord {
            event_id: format!("event:rec-{sequence}"),
            sequence,
            category: category.to_string(),
            session_id: "session:s".to_string(),
            branch_id: "branch:br".to_string(),
            summary: summary.to_string(),
            text: None,
            tool_name: None,
            output_digest: None,
        }
    }

    /// A turn whose host wired no log has no `recall` tool: the honest state of an unwired
    /// capability is absence, not a tool that always refuses. The summary compaction writes
    /// says the history is in the durable log, so the tool that reads it back must be
    /// reachable — and it is, through the constructor that takes a source (A06).
    #[test]
    fn the_production_registry_offers_recall_only_when_a_log_is_wired() {
        let dir = temp_dir("recall-wiring");
        assert!(
            crate::registry(&dir).get(RECALL_TOOL).is_none(),
            "a registry built without a source cannot offer a tool that reads one"
        );
        let source = FakeLog::new(vec![record(1, "user_intent", "hi")], Vec::new());
        assert!(
            crate::registry_with_recall(&dir, source)
                .get(RECALL_TOOL)
                .is_some(),
            "a wired registry must offer the tool it wired"
        );
        // The test surface keeps both additions separate and explicit.
        let both = crate::test_registry_with_recall(
            &dir,
            FakeLog::new(vec![record(1, "user_intent", "hi")], Vec::new()),
        );
        assert!(both.get(RECALL_TOOL).is_some());
        assert!(both.get("test.sleep").is_some());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The page comes back with the handles an earlier answer printed: sequences, ids, the
    /// cursor that continues it, and the scope the turn runs in — so a model can walk the
    /// history a compaction summarized instead of re-running the command that produced it.
    #[tokio::test]
    async fn recall_pages_the_branch_record_and_names_its_own_scope() {
        let dir = temp_dir("recall-page");
        let records: Vec<RecallRecord> = (1..=45)
            .map(|sequence| record(sequence, "tool_result", &format!("result {sequence}")))
            .collect();
        let source = FakeLog::new(records, Vec::new());
        let registry = crate::test_registry_with_recall(&dir, source.clone());
        let tool = registry.get(RECALL_TOOL).expect("registered");
        let ctx = context(&dir, "operation:o1");

        let prepared = tool
            .prepare(&json!({"fromSequence": 1, "limit": 20}), &ctx)
            .expect("prepare");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(execution.truncated, "45 records do not fit one page");
        let details = execution.details.clone().expect("details");
        assert_eq!(details["scope"]["sessionId"], json!("session:s"));
        assert_eq!(details["scope"]["branchId"], json!("branch:br"));
        assert_eq!(details["records"].as_array().map(Vec::len), Some(20));
        assert_eq!(details["total"], json!(45));
        let cursor = details["nextCursor"]
            .as_str()
            .expect("a page that is not the last carries a cursor")
            .to_string();
        let body = String::from_utf8(execution.output.clone().expect("body")).expect("utf8");
        assert!(body.contains("#1 event:rec-1 tool_result"), "{body}");
        assert!(body.len() <= pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES);
        assert!(
            body.contains("45 in total") && body.contains("cursor="),
            "{body}"
        );
        assert!(
            !body.contains("recall offset="),
            "recall listings continue only with cursor: {body}"
        );
        assert!(body.contains(&format!("cursor={cursor}")), "{body}");

        // The source is asked about the turn's scope, and the range the model named.
        let scopes = source.scopes.lock().expect("scopes").clone();
        assert_eq!(scopes[0].session_id, "session:s");
        assert_eq!(scopes[0].branch_id, "branch:br");
        let queries = source.queries();
        assert_eq!(
            queries[0],
            RecallQuery::Range {
                from: 1,
                to: None,
                limit: 20
            },
            "the page size the tool promised is the page size the source is asked for"
        );

        // Following the cursor walks the rest, and the last page says it is the last.
        let prepared = tool
            .prepare(&json!({"cursor": cursor, "limit": 20}), &ctx)
            .expect("prepare");
        let second = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        let details = second.details.clone().expect("details");
        assert_eq!(details["records"].as_array().map(Vec::len), Some(20));
        let cursor = details["nextCursor"].as_str().expect("more").to_string();
        let prepared = tool
            .prepare(&json!({"cursor": cursor, "limit": 20}), &ctx)
            .expect("prepare");
        let third = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        let details = third.details.clone().expect("details");
        assert_eq!(details["records"].as_array().map(Vec::len), Some(5));
        assert_eq!(
            details["nextCursor"],
            json!(null),
            "the walk ends: {details}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// When the answer budget drops records this page scanned, the continued page must start
    /// at the first record the reader has *not* seen. Handing back the source's own cursor
    /// skipped exactly the dropped ones (2026-12-02 review: #1-#4 shown, cursor at #21).
    #[tokio::test]
    async fn recall_continues_at_the_first_record_the_page_did_not_show() {
        let dir = temp_dir("recall-cursor-no-skip");
        // Long enough that a 20-record page cannot carry all twenty inside one answer.
        let records: Vec<RecallRecord> = (1..=45)
            .map(|sequence| {
                record(
                    sequence,
                    "tool_result",
                    &format!("result {sequence} {}", "y".repeat(400)),
                )
            })
            .collect();
        let source = FakeLog::new(records, Vec::new());
        let registry = crate::test_registry_with_recall(&dir, source.clone());
        let tool = registry.get(RECALL_TOOL).expect("registered");
        let ctx = context(&dir, "operation:o1");

        let prepared = tool
            .prepare(&json!({"fromSequence": 1, "limit": 20}), &ctx)
            .expect("prepare");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let details = execution.details.clone().expect("details");
        let shown = details["records"]
            .as_array()
            .map(Vec::len)
            .expect("records");
        assert!(shown < 20, "the budget must have dropped records: {shown}");
        let cursor = details["nextCursor"]
            .as_str()
            .expect("a page that dropped records continues somewhere")
            .to_string();
        assert_eq!(
            cursor,
            format!("cursor:{shown}"),
            "the cursor continues right after the last shown record, not after the scanned page"
        );

        // Following it lands on the first record the page did not show.
        let next_query = RecallQuery::Page {
            cursor: cursor.clone(),
            limit: 20,
        };
        let next = source
            .recall(&RecallScope::of(&ctx), &next_query)
            .expect("next page");
        match next {
            RecallAnswer::Records { records, .. } => {
                assert_eq!(records[0].sequence, shown as u64 + 1);
            }
            other => panic!("unexpected answer: {other:?}"),
        }
        let body = String::from_utf8(execution.output.clone().expect("body")).expect("utf8");
        assert!(body.len() <= pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// One branch is the whole window. A source that answers with another branch's record is
    /// refused, and the refusal does not carry the record it refused: the scope is the tool's
    /// rule, not the source's promise.
    #[tokio::test]
    async fn recall_refuses_a_record_from_another_branch() {
        let dir = temp_dir("recall-scope");
        let mut stray = record(7, "tool_result", "another branch's secret");
        stray.text = Some("SECRET-FROM-ANOTHER-BRANCH".to_string());
        let source = Arc::new(FakeLog {
            records: vec![stray],
            output: Vec::new(),
            queries: std::sync::Mutex::new(Vec::new()),
            scopes: std::sync::Mutex::new(Vec::new()),
            foreign: Some(("session:s".to_string(), "branch:other".to_string())),
        });
        let registry = crate::test_registry_with_recall(&dir, source);
        let tool = registry.get(RECALL_TOOL).expect("registered");
        let ctx = context(&dir, "operation:o1");
        let prepared = tool
            .prepare(&json!({"fromSequence": 1}), &ctx)
            .expect("prepare");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_ne!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert_eq!(execution.error_class, Some(ErrorClass::ExternalError));
        assert!(
            execution.summary.contains("branch:other"),
            "the refusal names the branch that was outside the window: {}",
            execution.summary
        );
        assert!(
            !String::from_utf8_lossy(execution.output.as_deref().unwrap_or_default())
                .contains("SECRET-FROM-ANOTHER-BRANCH"),
            "a refused record is not partly reported"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// There is no store to name: a database path, a file, or another session is not an
    /// argument of this tool, and asking for one is refused by name instead of being ignored
    /// into "the log is empty".
    #[test]
    fn recall_takes_no_store_path_and_no_foreign_scope() {
        let dir = temp_dir("recall-args");
        let source = FakeLog::new(vec![record(1, "user_intent", "hi")], Vec::new());
        let registry = crate::test_registry_with_recall(&dir, source);
        let tool = registry.get(RECALL_TOOL).expect("registered");
        let ctx = context(&dir, "operation:o1");
        for arguments in [
            json!({"path": "D:/profiles/p/store.sqlite"}),
            json!({"database": "store.sqlite"}),
            json!({"file": "log.jsonl"}),
            json!({"sessionId": "session:other"}),
            json!({"branch": "branch:other"}),
        ] {
            let error = tool
                .prepare(&arguments, &ctx)
                .expect_err("nothing outside the turn's own handles is an argument");
            assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
            let named = arguments
                .as_object()
                .and_then(|object| object.keys().next())
                .expect("a key");
            assert!(
                error.message.contains(named),
                "the refusal names {named}: {}",
                error.message
            );
        }
        // Two selectors are two questions, and neither is answered by precedence.
        let error = tool
            .prepare(&json!({"sequence": 1, "fromSequence": 1}), &ctx)
            .expect_err("ambiguous");
        assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
        // A page that would promise more than the descriptor does is refused, not clamped.
        assert!(tool
            .prepare(&json!({"fromSequence": 1, "limit": 21}), &ctx)
            .is_err());
        assert!(tool.prepare(&json!({"sequence": 0}), &ctx).is_err());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A tool result that was too long to carry inline is read back by the digest an earlier
    /// answer printed — paged, with the same continuation shape `fs.read` uses — so the model
    /// never has to re-run a command with side effects to see its own log (B06/A06).
    #[tokio::test]
    async fn recall_pages_a_recorded_output_by_its_digest() {
        let dir = temp_dir("recall-output");
        let output: Vec<u8> = (0..7_000).map(|index| (index % 251) as u8).collect();
        let digest = pet_kernel::canonical::sha256_digest(&output);
        let source = FakeLog::new(
            vec![record(1, "tool_result", "exec output")],
            output.clone(),
        );
        let registry = crate::test_registry_with_recall(&dir, source.clone());
        let tool = registry.get(RECALL_TOOL).expect("registered");
        let ctx = context(&dir, "operation:o1");

        let prepared = tool
            .prepare(
                &json!({"digest": digest, "offset": 0, "maxBytes": 16}),
                &ctx,
            )
            .expect("prepare");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert_eq!(
            execution.output.clone().expect("bytes"),
            output[..16].to_vec()
        );
        let details = execution.details.clone().expect("details");
        assert_eq!(details["totalBytes"], json!(output.len()));
        assert_eq!(details["nextOffset"], json!(16));
        assert_eq!(details["eof"], json!(false));
        assert_eq!(
            details["continuation"]["arguments"]["offset"].as_u64(),
            Some(16),
            "the continuation is a callable pointer: {details}"
        );
        assert_eq!(
            details["continuation"]["arguments"]["digest"],
            json!(digest),
            "and it keeps the digest it continues"
        );

        let prepared = tool
            .prepare(
                &json!({"digest": digest, "offset": 16, "maxBytes": 16}),
                &ctx,
            )
            .expect("prepare");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(
            execution.output.clone().expect("bytes"),
            output[16..32].to_vec()
        );
        let prepared = tool
            .prepare(&json!({"digest": digest}), &ctx)
            .expect("prepare default page");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        let page = execution.output.expect("default page");
        println!("recall default page: {} bytes", page.len());
        assert_eq!(page, output[..6_000]);
        assert!(tool
            .prepare(&json!({"digest": digest, "maxBytes": 6_001}), &ctx)
            .is_err());
        // The digest is validated before anything is read.
        let error = tool
            .prepare(&json!({"digest": "sha256:not-hex", "offset": 0}), &ctx)
            .expect_err("a digest that is not a digest");
        assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A record the log does not hold is a not-found answer, not a silent empty page: the
    /// difference between "nothing happened" and "you asked for the wrong id" is what a model
    /// needs to correct itself.
    #[tokio::test]
    async fn recall_says_a_record_is_missing_instead_of_empty() {
        let dir = temp_dir("recall-missing");
        let source = FakeLog::new(vec![record(1, "user_intent", "hi")], Vec::new());
        let registry = crate::test_registry_with_recall(&dir, source);
        let tool = registry.get(RECALL_TOOL).expect("registered");
        let ctx = context(&dir, "operation:o1");
        let prepared = tool
            .prepare(&json!({"sequence": 99}), &ctx)
            .expect("prepare");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Failed, "{execution:?}");
        assert_eq!(execution.error_class, Some(ErrorClass::NotFound));
        assert!(execution.summary.contains("99"), "{}", execution.summary);
        let _ = std::fs::remove_dir_all(&dir);
    }

    // -----------------------------------------------------------------------
    // B13: one plan, one home — the plan/todo tool and the snapshot around it
    // -----------------------------------------------------------------------

    /// A plan update answers with the canonical snapshot, and that snapshot is the fact the
    /// record keeps: the answer's digest is what the durable `tool_result` references, so the
    /// projection, a compaction and a recovery pass all read the same bytes (B13).
    #[tokio::test]
    async fn a_plan_update_is_the_snapshot_the_record_keeps() {
        let dir = temp_dir("plan-snapshot");
        let ctx = context(&dir, "operation:o1");
        let arguments = json!({"items": [
            {"id": "read", "text": "read the three documents", "status": "completed"},
            {"text": "write the failing test first", "status": "in_progress"},
            {"text": "fix the implementation", "status": "pending"},
        ]});
        let prepared = PlanUpdate.prepare(&arguments, &ctx).expect("prepare");
        let execution = PlanUpdate
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(
            execution.output_digest.is_some(),
            "the snapshot is the output, so the record can reference it"
        );
        let body = String::from_utf8(execution.output.clone().expect("snapshot")).expect("utf8");
        let plan = Plan::parse(&body).expect("the answer is the canonical snapshot");
        assert_eq!(plan.items.len(), 3);
        assert_eq!(plan.items[0].id, "read");
        assert_eq!(plan.items[0].status, PlanStatus::Completed);
        // An item without an id gets its position, so a status always names one item.
        assert_eq!(plan.items[1].id, "2");
        assert_eq!(
            plan.to_value(),
            serde_json::from_str::<Value>(&body).expect("json"),
            "reading the snapshot and writing it back is the same value"
        );

        let details = execution.details.clone().expect("details");
        assert_eq!(details["counts"]["total"], json!(3));
        assert_eq!(details["counts"]["completed"], json!(1));
        // The counts travel in the contract's own spelling (`inProgress`), the same one the
        // JSON payloads use, so a projection does not need a second name for the same field.
        assert_eq!(details["counts"]["inProgress"], json!(1));
        assert_eq!(details["counts"]["pending"], json!(1));
        assert_eq!(details["scope"]["sessionId"], json!("session:s"));
        assert_eq!(details["scope"]["branchId"], json!("branch:br"));
        assert_eq!(details["completion"], json!("remaining"));
        assert_eq!(details["completionBasis"], json!(PLAN_COMPLETION_BASIS));
        assert!(
            execution.summary.contains("1 in progress"),
            "the answer says the state without the model having to parse it: {}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Marking every item completed is a claim about the model's own work. It must not read as
    /// acceptance anywhere: not in the answer, not in the details, and not in the one function a
    /// projection would call to ask whether the plan is finished.
    #[tokio::test]
    async fn an_all_completed_plan_is_a_model_claim_not_a_verification() {
        let dir = temp_dir("plan-claim");
        let ctx = context(&dir, "operation:o1");
        let arguments = json!({"items": [
            {"text": "step one", "status": "completed"},
            {"text": "step two", "status": "completed"},
        ]});
        let prepared = PlanUpdate.prepare(&arguments, &ctx).expect("prepare");
        let execution = PlanUpdate
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let details = execution.details.clone().expect("details");
        assert_eq!(details["completion"], json!("all_completed_by_model"));
        assert_eq!(
            details["completionBasis"],
            json!("model_claim"),
            "the only basis this tool can offer: {details}"
        );
        assert_eq!(
            details["verificationEvidence"],
            json!(false),
            "a plan is not evidence: {details}"
        );
        assert!(
            execution.summary.contains("not a verification"),
            "the sentence the model reads must not sound like acceptance: {}",
            execution.summary
        );
        assert!(
            !execution.summary.contains("verified"),
            "nothing here may say a turn is verified: {}",
            execution.summary
        );

        let plan = Plan::parse(
            &String::from_utf8(execution.output.clone().expect("snapshot")).expect("utf8"),
        )
        .expect("snapshot");
        assert_eq!(plan.completion(), PlanCompletion::AllCompletedByModel);
        assert_eq!(
            plan.completion().basis(),
            PLAN_COMPLETION_BASIS,
            "the projection's own answer is the same claim, not a stronger one"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The projection is a fold over the snapshots the branch's log holds: the last one wins,
    /// and an unreadable one is an error rather than a step that is quietly skipped. UI,
    /// compaction and recovery all call this, so they cannot disagree about what the plan is.
    #[tokio::test]
    async fn the_plan_a_log_holds_is_its_last_snapshot() {
        let dir = temp_dir("plan-fold");
        let ctx = context(&dir, "operation:o1");
        let mut snapshots: Vec<String> = Vec::new();
        for arguments in [
            json!({"items": [{"text": "first version", "status": "pending"}]}),
            json!({"items": [
                {"text": "first version", "status": "completed"},
                {"text": "second version", "status": "in_progress"},
            ]}),
        ] {
            let prepared = PlanUpdate.prepare(&arguments, &ctx).expect("prepare");
            let execution = PlanUpdate
                .execute(&prepared, ctx.clone(), CancelToken::new())
                .await;
            snapshots.push(
                String::from_utf8(execution.output.clone().expect("snapshot")).expect("utf8"),
            );
        }
        let plan = Plan::latest(snapshots.iter().map(String::as_str))
            .expect("the fold reads its own snapshots")
            .expect("two snapshots are a plan");
        assert_eq!(plan.items.len(), 2);
        assert_eq!(plan.items[1].status, PlanStatus::InProgress);

        // A snapshot the fold cannot read is named, not skipped.
        let poisoned = [snapshots[0].as_str(), "{\"items\": \"not an array\"}"];
        let error = Plan::latest(poisoned).expect_err("an unreadable snapshot is an error");
        assert!(
            error.0.contains("items"),
            "the error names what it could not read: {error}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A plan the tool cannot record is refused field by field, before anything is written: a
    /// silent repair would leave the model believing it recorded a step that does not exist.
    #[test]
    fn plan_refuses_a_list_it_cannot_record() {
        let dir = temp_dir("plan-refuse");
        let ctx = context(&dir, "operation:o1");
        let too_many: Vec<Value> = (0..PLAN_MAX_ITEMS + 1)
            .map(|index| json!({"text": format!("step {index}"), "status": "pending"}))
            .collect();
        let cases = vec![
            json!({"items": "step one"}),
            json!({}),
            json!({"items": [], "path": "D:/plan.json"}),
            json!({"items": [{"text": "a", "status": "pending", "owner": "me"}]}),
            json!({"items": [{"text": "   ", "status": "pending"}]}),
            json!({"items": [{"text": "a", "status": "doing"}]}),
            json!({"items": [{"text": "a", "status": "pending"}, {"text": "b", "status": "pending", "id": "1"}]}),
            json!({"items": [{"text": "x".repeat(PLAN_ITEM_MAX_CHARS + 1), "status": "pending"}]}),
            json!({"items": too_many}),
            json!({"items": [{"text": 7, "status": "pending"}]}),
        ];
        for arguments in cases {
            let error = PlanUpdate
                .prepare(&arguments, &ctx)
                .expect_err(&format!("{arguments} must be refused"));
            assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
            assert!(
                error.message.starts_with("plan.update:"),
                "the refusal names the tool: {}",
                error.message
            );
        }
        // An empty plan is legal — it is how a plan is cleared — and it says so.
        PlanUpdate
            .prepare(&json!({"items": []}), &ctx)
            .expect("an empty plan clears the record");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_legacy_plan_starts_at_zero_and_server_update_writes_v1() {
        let legacy =
            Plan::parse(r#"{"items":[{"id":"a","text":"old","status":"pending"}]}"#).unwrap();
        assert_eq!(legacy.revision(), 0);
        let next =
            Plan::parse(r#"{"items":[{"id":"a","text":"new","status":"pending"}]}"#).unwrap();
        let revision = PlanRevision::between("plan:session:one/branch:main", &legacy, &next);
        assert_eq!(revision.revision, 1);
        assert_eq!(revision.base_revision, 0);
        let mut persisted = next;
        persisted.revision = Some(revision.revision);
        let reloaded = Plan::parse(&persisted.to_value().to_string()).unwrap();
        assert_eq!(reloaded.revision(), 1);
        assert_eq!(revision.replaced_ids, ["a"]);
    }

    #[test]
    fn plan_revision_diff_is_server_derived_and_ignores_append_for_existing_items() {
        let base =
            Plan::parse(r#"{"items":[{"id":"a","text":"keep","status":"pending"}]}"#).unwrap();
        let appended = Plan::parse(r#"{"items":[{"id":"a","text":"keep","status":"pending"},{"id":"b","text":"new","status":"pending"}]}"#).unwrap();
        let revision = PlanRevision::between("plan:session-branch", &base, &appended);
        assert_eq!(revision.base_revision, 0);
        assert_eq!(revision.revision, 1);
        assert!(revision.changed);
        assert!(revision.removed_ids.is_empty());
        assert!(revision.replaced_ids.is_empty());

        let replaced =
            Plan::parse(r#"{"items":[{"id":"a","text":"changed","status":"pending"}]}"#).unwrap();
        let revision = PlanRevision::between("plan:session-branch", &base, &replaced);
        assert_eq!(revision.replaced_ids, ["a"]);
        assert!(revision.removed_ids.is_empty());

        let deleted = Plan::parse(r#"{"items":[]}"#).unwrap();
        let revision = PlanRevision::between("plan:session-branch", &base, &deleted);
        assert_eq!(revision.removed_ids, ["a"]);
        assert!(revision.replaced_ids.is_empty());
    }

    /// The live block a plan writes is its canonical rendering under the server's own snapshot
    /// digest, and two updates that say the same thing produce the same text — that equality is
    /// the writer's "do not rewrite the cached head" rule. A cleared plan has no block text, so
    /// the caller retires the key instead of rendering "the plan is empty" as a standing fact.
    #[test]
    fn a_plan_live_block_is_the_server_snapshot_and_the_same_plan_is_the_same_text() {
        let base = Plan::parse(r#"{"items":[]}"#).expect("an empty base");
        let plan = Plan::parse(
            r#"{"items":[{"id":"a","text":"read the log","status":"pending"},{"id":"b","text":"write the report","status":"in_progress"}]}"#,
        )
        .expect("a plan");
        let first = PlanRevision::between("plan:s/b", &base, &plan);
        let value = plan
            .live_block_value(&first)
            .expect("a plan with items has a block");
        assert!(
            value.contains(&first.snapshot_digest),
            "the block names the server's snapshot: {value}"
        );
        assert!(
            value.contains("1. [pending] read the log")
                && value.contains("2. [in_progress] write the report"),
            "the block is the plan as the server renders it: {value}"
        );

        // The same items recorded again are a new revision number but the same statement.
        let repeated = PlanRevision::between("plan:s/b", &plan, &plan);
        assert_eq!(
            plan.live_block_value(&repeated).as_deref(),
            Some(value.as_str()),
            "a repeated plan must not read as a new fact"
        );

        let moved = Plan::parse(
            r#"{"items":[{"id":"a","text":"read the log","status":"completed"},{"id":"b","text":"write the report","status":"in_progress"}]}"#,
        )
        .expect("a progressed plan");
        let moved_revision = PlanRevision::between("plan:s/b", &plan, &moved);
        assert_ne!(
            moved.live_block_value(&moved_revision).as_deref(),
            Some(value.as_str()),
            "a status change is a new statement"
        );

        let cleared = Plan::parse(r#"{"items":[]}"#).expect("a cleared plan");
        assert_eq!(
            cleared.live_block_value(&moved_revision),
            None,
            "an empty plan is retired, not rendered as a standing step"
        );
    }

    #[test]
    fn a_legacy_plan_snapshot_round_trips_without_inventing_a_revision() {
        let legacy = r#"{"items":[{"id":"old","text":"legacy","status":"pending"}]}"#;
        let plan = Plan::parse(legacy).expect("legacy snapshot parses");
        assert_eq!(plan.revision(), 0);
        let round_trip = Plan::parse(&plan.to_value().to_string()).expect("round trip parses");
        assert_eq!(round_trip, plan);
        assert!(round_trip.revision.is_none());
    }

    /// A plan snapshot **declares the bounds it was validated against**, and the reader takes
    /// them from the declaration instead of restating them.
    ///
    /// Why this exists: the desktop app stores the snapshot and later decides whether a stored
    /// copy still fits. If it kept its own copy of 50/400, changing the bounds here would leave
    /// the app refusing plans this engine accepts (and the numbers would drift silently). The
    /// declaration travels in the same bytes as the plan, so the read-back path has it too.
    #[tokio::test]
    async fn a_plan_snapshot_declares_the_bounds_it_was_validated_against() {
        let dir = temp_dir("plan-limits");
        let ctx = context(&dir, "operation:o1");
        let arguments = json!({"items": [{"text": "one", "status": "pending"}]});
        let prepared = PlanUpdate.prepare(&arguments, &ctx).expect("prepare");
        let execution = PlanUpdate
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let details = execution.details.clone().expect("details");
        assert_eq!(
            details["limits"],
            json!({
                "maxItems": PLAN_MAX_ITEMS,
                "maxItemChars": PLAN_ITEM_MAX_CHARS,
                "maxIdChars": PLAN_ID_MAX_CHARS,
            }),
            "the answer declares the bounds it enforced: {details}"
        );
        let body = String::from_utf8(execution.output.clone().expect("snapshot")).expect("utf8");
        let plan = Plan::parse(&body).expect("the answer is the canonical snapshot");
        assert_eq!(plan.limits, Some(PlanLimits::CURRENT));
        assert_eq!(
            serde_json::from_str::<Value>(&body).expect("json")["limits"]["maxItems"],
            json!(PLAN_MAX_ITEMS),
            "the declaration travels with the plan bytes, so a read-back has it too: {body}"
        );

        // A snapshot that declares other bounds is read with **those** bounds: this is the
        // property the app depends on when the numbers here change.
        let other = r#"{"items":[{"id":"1","text":"one","status":"pending"}],
                        "limits":{"maxItems":7,"maxItemChars":33,"maxIdChars":9}}"#;
        let declared = Plan::parse(other).expect("a declared snapshot reads");
        assert_eq!(
            declared.limits,
            Some(PlanLimits {
                max_items: 7,
                max_item_chars: 33,
                max_id_chars: 9,
            })
        );
        assert_eq!(
            declared.to_value()["limits"],
            json!({"maxItems": 7, "maxItemChars": 33, "maxIdChars": 9}),
            "reading and writing back keeps the declaration it found"
        );

        // A snapshot written before the declaration existed still reads: it simply does not
        // claim any bound, and the reader must not invent one.
        let legacy = r#"{"items":[{"id":"1","text":"one","status":"pending"}]}"#;
        let older = Plan::parse(legacy).expect("a snapshot without limits still reads");
        assert_eq!(older.limits, None);
        assert!(
            older.to_value().get("limits").is_none(),
            "no bound was declared, so none is added: {}",
            older.to_value()
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The plan tool is part of the production set: a Harness turn has to be able to record what
    /// it is doing, or the ledger a host injects is the only plan in the room.
    #[test]
    fn the_production_registry_carries_the_plan_tool() {
        let dir = temp_dir("plan-registry");
        let registry = crate::registry(&dir);
        let tool = registry
            .get(PLAN_TOOL)
            .expect("the plan tool is production");
        let descriptor = tool.descriptor();
        assert_eq!(descriptor.effect_class, EffectClass::Read);
        assert!(
            !descriptor.read_only,
            "it changes the plan even though it writes no file"
        );
        assert!(!descriptor.concurrent_safe);
        assert_eq!(descriptor.approval_requirement, ApprovalRequirement::None);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Delivery checks travel beside the steps through the same tool answer, the same snapshot
    /// bytes and the same parse: the engine never carries them in a second place.
    #[tokio::test]
    async fn plan_delivery_checks_round_trip_through_tool_snapshot_and_parse() {
        let dir = temp_dir("plan-delivery-checks");
        let ctx = context(&dir, "operation:o1");
        let arguments = json!({
            "items": [
                {"id": "build", "text": "build the report", "status": "completed"},
            ],
            "deliveryChecks": [
                {
                    "id": "artifact",
                    "requirement": "the report file exists with all sections",
                    "required": true,
                    "status": "addressed",
                    "evidence": "opened report.md and re-read section 3",
                },
                {
                    "id": "api-shape",
                    "requirement": "existing callers keep their arguments",
                    "status": "pending",
                },
                {
                    "id": "polish",
                    "requirement": "extra glossary",
                    "required": false,
                    "status": "blocked",
                    "evidence": "waiting on user glossary",
                },
            ],
        });
        let prepared = PlanUpdate.prepare(&arguments, &ctx).expect("prepare");
        let execution = PlanUpdate
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        let body = String::from_utf8(execution.output.clone().expect("snapshot")).expect("utf8");
        let plan = Plan::parse(&body).expect("snapshot parses");
        assert_eq!(plan.items.len(), 1);
        assert_eq!(plan.delivery_checks.len(), 3);

        let first = &plan.delivery_checks[0];
        assert_eq!(first.id, "artifact");
        assert_eq!(
            first.requirement,
            "the report file exists with all sections"
        );
        assert!(first.required);
        assert_eq!(first.status, DeliveryCheckStatus::Addressed);
        assert_eq!(
            first.evidence.as_deref(),
            Some("opened report.md and re-read section 3")
        );
        let second = &plan.delivery_checks[1];
        assert!(second.required, "required defaults to true");
        assert_eq!(second.status, DeliveryCheckStatus::Pending);
        assert_eq!(second.evidence, None);
        let third = &plan.delivery_checks[2];
        assert!(!third.required, "false marks an optional enhancement");
        assert_eq!(third.status, DeliveryCheckStatus::Blocked);
        assert_eq!(third.evidence.as_deref(), Some("waiting on user glossary"));

        assert_eq!(
            plan.to_value(),
            serde_json::from_str::<Value>(&body).expect("json"),
            "reading and writing the snapshot back is the same value"
        );
        let snapshot = plan.to_value();
        assert_eq!(snapshot["deliveryChecks"][0]["status"], json!("addressed"));
        assert_eq!(snapshot["deliveryChecks"][1]["required"], json!(true));
        assert!(
            snapshot["deliveryChecks"][1].get("evidence").is_none(),
            "no evidence was given, so none is invented: {snapshot}"
        );
        assert_eq!(
            snapshot["deliveryChecks"][0]["evidence"],
            json!("opened report.md and re-read section 3")
        );

        // The details the loop derives its revision from carry the same checks.
        let details = execution.details.clone().expect("details");
        assert_eq!(
            details["plan"]["deliveryChecks"], snapshot["deliveryChecks"],
            "the revision/projection path reads the same snapshot bytes: {details}"
        );
        // A check status is only ever the model's statement.
        assert_eq!(details["verificationEvidence"], json!(false));
        assert_eq!(details["completionBasis"], PLAN_COMPLETION_BASIS);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Old snapshots carry no `deliveryChecks` and old calls pass none: both keep working
    /// without growing an empty field into the stored bytes.
    #[test]
    fn a_legacy_plan_without_delivery_checks_round_trips_unchanged() {
        let legacy = r#"{"items":[{"id":"old","text":"legacy","status":"pending"}],"limits":{"maxItems":7,"maxItemChars":33,"maxIdChars":9},"revision":3}"#;
        let plan = Plan::parse(legacy).expect("legacy snapshot parses");
        assert!(plan.delivery_checks.is_empty());
        let value = plan.to_value();
        assert!(
            value.get("deliveryChecks").is_none(),
            "an old snapshot does not gain an empty checks array: {value}"
        );
        assert_eq!(
            value,
            serde_json::from_str::<Value>(legacy).expect("legacy json"),
            "writing back an old snapshot keeps its shape"
        );
        let round_trip = Plan::parse(&value.to_string()).expect("round trip parses");
        assert_eq!(round_trip, plan);

        let dir = temp_dir("plan-legacy-call");
        let ctx = context(&dir, "operation:o1");
        PlanUpdate
            .prepare(
                &json!({"items": [{"text": "one", "status": "pending"}]}),
                &ctx,
            )
            .expect("a call without deliveryChecks still prepares");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// `required` is omitted-or-true; evidence is optional; a blank evidence string is read as
    /// no evidence, while a non-string evidence is refused.
    #[test]
    fn plan_refuses_malformed_delivery_checks_and_normalizes_empty_evidence() {
        let dir = temp_dir("plan-check-refuse");
        let ctx = context(&dir, "operation:o1");
        let too_many: Vec<Value> = (0..PLAN_MAX_ITEMS + 1)
            .map(|index| json!({"requirement": format!("check {index}"), "status": "pending"}))
            .collect();
        let cases = vec![
            json!({"items": [], "deliveryChecks": "check one"}),
            json!({"items": [], "deliveryChecks": ["check one"]}),
            json!({"items": [], "deliveryChecks": [{"status": "pending"}]}),
            json!({"items": [], "deliveryChecks": [{"requirement": "  ", "status": "pending"}]}),
            json!({"items": [], "deliveryChecks": [{"requirement": "x".repeat(PLAN_ITEM_MAX_CHARS + 1), "status": "pending"}]}),
            json!({"items": [], "deliveryChecks": [{"requirement": "r", "status": "done"}]}),
            json!({"items": [], "deliveryChecks": [{"requirement": "r", "status": "pending", "evidence": "x".repeat(PLAN_ITEM_MAX_CHARS + 1)}]}),
            json!({"items": [], "deliveryChecks": [{"requirement": "r", "status": "pending", "evidence": 7}]}),
            json!({"items": [], "deliveryChecks": [{"requirement": "r", "status": "pending", "required": "yes"}]}),
            json!({"items": [], "deliveryChecks": [{"requirement": "r", "status": "pending", "id": "1"}, {"requirement": "s", "status": "pending", "id": "1"}]}),
            json!({"items": [], "deliveryChecks": [{"requirement": "r", "status": "pending", "owner": "me"}]}),
            json!({"items": [], "deliveryChecks": [{"requirement": "r", "status": "pending", "id": "   "}]}),
            json!({"items": [], "deliveryChecks": too_many}),
        ];
        for arguments in cases {
            let error = PlanUpdate
                .prepare(&arguments, &ctx)
                .expect_err(&format!("{arguments} must be refused"));
            assert_eq!(error.class, ErrorClass::InvalidInput, "{error:?}");
            assert!(
                error.message.starts_with("plan.update:"),
                "the refusal names the tool: {}",
                error.message
            );
        }
        // An empty check list is legal and stays absent from the canonical snapshot.
        let prepared = PlanUpdate
            .prepare(&json!({"items": [], "deliveryChecks": []}), &ctx)
            .expect("an empty check list is legal");
        let plan = plan_from_arguments(&prepared.arguments).expect("valid plan");
        assert!(plan.delivery_checks.is_empty());
        assert!(plan.to_value().get("deliveryChecks").is_none());
        // A blank evidence string is the same as no evidence, not an invented reference.
        for blank in [json!(""), json!("   "), json!(null)] {
            let prepared = PlanUpdate
                .prepare(
                    &json!({"items": [], "deliveryChecks": [{"requirement": "r", "status": "pending", "evidence": blank}]}),
                    &ctx,
                )
                .expect("blank evidence is optional");
            let plan = plan_from_arguments(&prepared.arguments).expect("valid plan");
            assert_eq!(plan.delivery_checks[0].evidence, None);
            assert!(plan.to_value()["deliveryChecks"][0]
                .get("evidence")
                .is_none());
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn plan_snapshot_parse_refuses_malformed_delivery_checks() {
        for snapshot in [
            r#"{"items":[],"deliveryChecks":"nope"}"#,
            r#"{"items":[],"deliveryChecks":[{"requirement":"r","status":"verified"}]}"#,
            r#"{"items":[],"deliveryChecks":[{"requirement":"r","status":"pending","required":"yes"}]}"#,
            r#"{"items":[],"deliveryChecks":[{"requirement":"r","status":"pending","id":"a"},{"requirement":"s","status":"pending","id":"a"}]}"#,
            r#"{"items":[],"deliveryChecks":[{"status":"pending"}]}"#,
        ] {
            let error = Plan::parse(snapshot)
                .expect_err(&format!("{snapshot} must be an unreadable snapshot"));
            assert!(!error.0.is_empty());
        }
        // Defaults on read: position id, required true, evidence absent; blank evidence is
        // normalized the same way.
        let plan = Plan::parse(
            r#"{"items":[],"deliveryChecks":[{"requirement":"r","status":"pending"},{"requirement":"s","status":"pending","evidence":""}]}"#,
        )
        .expect("a minimal check reads");
        assert_eq!(plan.delivery_checks[0].id, "1");
        assert_eq!(plan.delivery_checks[1].id, "2");
        assert!(plan.delivery_checks[0].required);
        assert_eq!(plan.delivery_checks[0].evidence, None);
        assert_eq!(plan.delivery_checks[1].evidence, None);
    }

    /// Delivery checks are part of the snapshot the revision hashes and compares: adding or
    /// moving one changes the digest and `changed`, while repeating it does not.
    #[test]
    fn delivery_check_changes_move_the_digest_and_mark_the_revision_changed() {
        let base = Plan::parse(r#"{"items":[{"id":"a","text":"work","status":"pending"}]}"#)
            .expect("base");
        let mut checked = Plan::parse(
            r#"{"items":[{"id":"a","text":"work","status":"pending"}],"deliveryChecks":[{"id":"result","requirement":"the artifact exists","status":"pending"}]}"#,
        )
        .expect("checked");
        let added = PlanRevision::between("plan:s/b", &base, &checked);
        checked.revision = Some(added.revision);
        assert_eq!(added.revision, 1);
        assert!(added.changed, "adding a delivery check is a changed plan");
        assert_ne!(
            added.snapshot_digest,
            PlanRevision::between("plan:s/b", &base, &base).snapshot_digest,
            "the digest covers deliveryChecks"
        );
        assert!(added.removed_ids.is_empty());
        assert!(added.replaced_ids.is_empty());

        let progressed = Plan::parse(
            r#"{"items":[{"id":"a","text":"work","status":"pending"}],"deliveryChecks":[{"id":"result","requirement":"the artifact exists","status":"addressed","evidence":"ran cargo test"}]}"#,
        )
        .expect("progressed");
        let moved = PlanRevision::between("plan:s/b", &checked, &progressed);
        assert!(
            moved.changed,
            "a check status or evidence change is a changed plan"
        );
        assert_ne!(moved.snapshot_digest, added.snapshot_digest);
        assert_eq!(moved.revision, 2);

        let repeated = PlanRevision::between("plan:s/b", &progressed, &progressed);
        assert!(!repeated.changed, "the same checks are not a changed plan");
        assert_eq!(repeated.snapshot_digest, moved.snapshot_digest);
    }

    /// The snapshot bytes a compacted/recovered branch reads through `latest` keep their
    /// checks, and the live block carries them so context assembly does not drop the list.
    #[tokio::test]
    async fn delivery_checks_survive_log_fold_and_snapshot_rewrite() {
        let dir = temp_dir("plan-check-recovery");
        let ctx = context(&dir, "operation:o1");
        let arguments = json!({
            "items": [{"id": "step", "text": "produce the file", "status": "in_progress"}],
            "deliveryChecks": [
                {"id": "result", "requirement": "file has section one", "status": "pending"},
                {"id": "relation", "requirement": "part two matches part one", "status": "pending"},
            ],
        });
        let prepared = PlanUpdate.prepare(&arguments, &ctx).expect("prepare");
        let execution = PlanUpdate
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        let body = String::from_utf8(execution.output.expect("snapshot")).expect("utf8");

        // The loop attaches revision and planRevision to the stored bytes after this answer.
        let mut stored: Value = serde_json::from_str(&body).expect("json");
        stored["revision"] = json!(4);
        stored["planRevision"] = json!({"revision": 4});
        let stored = stored.to_string();

        let recovered = Plan::latest([body.as_str(), stored.as_str()])
            .expect("the log fold reads")
            .expect("two snapshots are a plan");
        assert_eq!(recovered.revision(), 4);
        assert_eq!(recovered.delivery_checks.len(), 2);
        assert_eq!(recovered.delivery_checks[0].id, "result");
        assert_eq!(
            recovered.delivery_checks[1].requirement,
            "part two matches part one"
        );
        assert_eq!(
            recovered.to_value()["deliveryChecks"],
            serde_json::from_str::<Value>(&body).expect("json")["deliveryChecks"]
        );

        let revision = PlanRevision::between("plan:s/b", &Plan::default(), &recovered);
        let block = recovered
            .live_block_value(&revision)
            .expect("a plan with checks has a block");
        assert!(
            block.contains("file has section one") && block.contains("part two matches part one"),
            "the live block carries the delivery checks: {block}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A checks-only plan is not an empty plan: the summary and completion say there are
    /// delivery requirements, while a required open check is still only a model claim.
    #[tokio::test]
    async fn a_plan_with_only_delivery_checks_is_not_reported_empty() {
        let dir = temp_dir("plan-checks-only");
        let ctx = context(&dir, "operation:o1");

        let arguments = json!({"items": [], "deliveryChecks": [
            {"id": "result", "requirement": "the artifact exists", "status": "pending"},
            {"id": "polish", "requirement": "extra glossary", "required": false, "status": "blocked"},
        ]});
        let prepared = PlanUpdate.prepare(&arguments, &ctx).expect("prepare");
        let execution = PlanUpdate
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(
            !execution.summary.contains("the plan is empty"),
            "a checks-only plan is not empty: {}",
            execution.summary
        );
        assert!(
            execution.summary.contains("no execution steps")
                && execution.summary.contains("delivery check"),
            "the summary names the missing steps and the delivery requirement: {}",
            execution.summary
        );
        assert!(
            !execution.summary.contains("verified"),
            "a check status is not verification: {}",
            execution.summary
        );
        let details = execution.details.clone().expect("details");
        assert_eq!(details["completion"], json!("remaining"));
        assert_eq!(details["completionBasis"], json!(PLAN_COMPLETION_BASIS));
        assert_eq!(details["verificationEvidence"], json!(false));
        let plan = Plan::parse(
            &String::from_utf8(execution.output.clone().expect("snapshot")).expect("utf8"),
        )
        .expect("snapshot");
        assert_eq!(plan.completion(), PlanCompletion::Remaining { open: 1 });

        // Optional enhancements must not keep the plan open; addressed is still a model claim.
        let addressed = json!({"items": [], "deliveryChecks": [
            {"id": "result", "requirement": "the artifact exists", "status": "addressed", "evidence": "ls out.txt"},
            {"id": "polish", "requirement": "extra glossary", "required": false, "status": "pending"},
        ]});
        let prepared = PlanUpdate.prepare(&addressed, &ctx).expect("prepare");
        let execution = PlanUpdate
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.outcome, Outcome::Succeeded, "{execution:?}");
        assert!(
            !execution.summary.contains("the plan is empty")
                && execution.summary.contains("delivery check"),
            "{}",
            execution.summary
        );
        assert!(
            !execution.summary.contains("verified"),
            "{}",
            execution.summary
        );
        let details = execution.details.clone().expect("details");
        assert_eq!(
            details["completion"],
            json!("required_checks_addressed_by_model")
        );
        assert_eq!(details["completionBasis"], json!(PLAN_COMPLETION_BASIS));
        assert_eq!(details["verificationEvidence"], json!(false));
        let plan = Plan::parse(
            &String::from_utf8(execution.output.clone().expect("snapshot")).expect("utf8"),
        )
        .expect("snapshot");
        assert_eq!(
            plan.completion(),
            PlanCompletion::RequiredChecksAddressedByModel
        );
        assert_eq!(plan.completion().basis(), PLAN_COMPLETION_BASIS);

        // Both lists empty is still the one thing that reads as an empty plan.
        let empty = json!({"items": [], "deliveryChecks": []});
        let prepared = PlanUpdate.prepare(&empty, &ctx).expect("prepare");
        let execution = PlanUpdate
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        assert_eq!(execution.summary, "the plan is empty");
        let details = execution.details.clone().expect("details");
        assert_eq!(details["completion"], json!("empty"));
        let plan = Plan::parse(
            &String::from_utf8(execution.output.clone().expect("snapshot")).expect("utf8"),
        )
        .expect("snapshot");
        assert_eq!(plan.completion(), PlanCompletion::Empty);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Omitting `deliveryChecks` keeps the checks already on record, `[]` clears them, and a
    /// full array replaces them; `items` keeps its whole-list replacement semantics.
    #[test]
    fn plan_update_preserves_checks_when_the_argument_is_omitted() {
        let prior = Plan::parse(
            &json!({
                "items": [{"id": "a", "text": "work", "status": "pending"}],
                "deliveryChecks": [
                    {"id": "result", "requirement": "artifact exists", "required": true, "status": "addressed", "evidence": "ls out.txt"},
                    {"id": "polish", "requirement": "extra glossary", "required": false, "status": "pending"},
                ],
                "limits": {
                    "maxItems": PLAN_MAX_ITEMS,
                    "maxItemChars": PLAN_ITEM_MAX_CHARS,
                    "maxIdChars": PLAN_ID_MAX_CHARS,
                },
            })
            .to_string(),
        )
        .expect("prior plan");
        let omitted = apply_plan_update(
            &json!({"items": [{"id": "a", "text": "work", "status": "completed"}]}),
            &prior,
        )
        .expect("items-only update");
        assert_eq!(
            omitted.delivery_checks, prior.delivery_checks,
            "omitting deliveryChecks keeps the existing checks"
        );
        assert_eq!(omitted.items[0].status, PlanStatus::Completed);
        assert_eq!(
            omitted.to_value()["deliveryChecks"],
            prior.to_value()["deliveryChecks"],
            "the canonical snapshot carries the preserved checks"
        );

        let same = apply_plan_update(
            &json!({"items": [{"id": "a", "text": "work", "status": "pending"}]}),
            &prior,
        )
        .expect("same update");
        let same_revision = PlanRevision::between("plan:s/b", &prior, &same);
        assert!(
            !same_revision.changed,
            "an items-only call that repeats the plan is not a changed plan"
        );

        let cleared = apply_plan_update(
            &json!({"items": [{"id": "a", "text": "work", "status": "pending"}], "deliveryChecks": []}),
            &prior,
        )
        .expect("explicit clear");
        assert!(cleared.delivery_checks.is_empty(), "[] clears the checks");
        assert!(
            cleared.to_value().get("deliveryChecks").is_none(),
            "a cleared list is absent from the canonical snapshot"
        );
        assert!(
            PlanRevision::between("plan:s/b", &prior, &cleared).changed,
            "clearing the checks changes the plan"
        );

        let replaced = apply_plan_update(
            &json!({"items": [{"id": "a", "text": "work", "status": "pending"}], "deliveryChecks": [{"id": "new", "requirement": "new result", "status": "pending"}]}),
            &prior,
        )
        .expect("full replacement");
        assert_eq!(replaced.delivery_checks.len(), 1);
        assert_eq!(replaced.delivery_checks[0].id, "new");
        let replaced_revision = PlanRevision::between("plan:s/b", &prior, &replaced);
        assert!(replaced_revision.changed);
        assert_ne!(
            replaced_revision.snapshot_digest,
            PlanRevision::between("plan:s/b", &prior, &prior).snapshot_digest
        );
    }

    /// The read-only API returns the stored checks themselves, split by whether they gate the
    /// result; evidence and status arrive intact and optional checks stay separate.
    #[test]
    fn effective_delivery_checks_split_required_and_optional_references() {
        let plan = Plan::parse(
            r#"{"items":[],"deliveryChecks":[
                {"id":"req-done","requirement":"artifact exists","status":"addressed","evidence":"re-read out.txt"},
                {"id":"req-open","requirement":"tests pass","status":"blocked","evidence":"cargo test failed"},
                {"id":"opt","requirement":"extra glossary","required":false,"status":"pending"}
            ]}"#,
        )
        .expect("plan");
        let (required, optional) = plan.effective_delivery_checks();
        assert_eq!(required.len(), 2);
        assert_eq!(optional.len(), 1);
        assert!(required.iter().all(|check| check.required));
        assert!(optional.iter().all(|check| !check.required));
        assert_eq!(required[0].id, "req-done");
        assert_eq!(required[0].status, DeliveryCheckStatus::Addressed);
        assert_eq!(required[0].evidence.as_deref(), Some("re-read out.txt"));
        assert_eq!(required[1].status, DeliveryCheckStatus::Blocked);
        assert_eq!(optional[0].id, "opt");
        assert!(
            std::ptr::eq(required[0], &plan.delivery_checks[0])
                && std::ptr::eq(optional[0], &plan.delivery_checks[2]),
            "the API returns references to the stored checks, not a copied projection"
        );
    }

    #[test]
    fn unique_staging_paths_are_distinct_and_keep_the_dead_staging_shape() {
        let dir = std::env::temp_dir().join(format!(
            "pet-tools-staging-names-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let target = dir.join("note.txt");
        let mut seen = std::collections::BTreeSet::new();
        for _ in 0..64 {
            let staged = unique_staging_path(&target);
            assert!(
                seen.insert(staged.clone()),
                "duplicate staging path {staged:?}"
            );
            let name = staged
                .file_name()
                .expect("staging name")
                .to_string_lossy()
                .to_string();
            assert_eq!(
                staging_pid_of(&name),
                Some(std::process::id()),
                "unique staging name must keep the sweep's dead-pid suffix: {name}"
            );
        }
        let first = unique_sibling_path(&target, "merge-old");
        let second = unique_sibling_path(&target, "merge-old");
        assert_ne!(first, second);
    }

    fn staging_siblings(dir: &Path, target_name: &str) -> Vec<String> {
        let prefix = format!(".{target_name}.");
        let mut names: Vec<String> = std::fs::read_dir(dir)
            .expect("list")
            .flatten()
            .map(|entry| entry.file_name().to_string_lossy().into_owned())
            .filter(|name| name.starts_with(&prefix) && name.contains(".tmp-"))
            .collect();
        names.sort();
        names
    }

    fn failing_stage_test(label: &str, fail_sync: bool) {
        let dir = temp_dir(label);
        let target = dir.join("note.txt");
        std::fs::write(&target, b"original bytes").expect("original");
        let sentinel_unique = unique_staging_path(&target);
        std::fs::write(&sentinel_unique, b"another writer's staging").expect("sentinel");
        let sentinel_named = dir.join(format!(".note.txt.tmp-{}", std::process::id()));
        std::fs::write(&sentinel_named, b"another writer's older staging").expect("sentinel name");
        let mut expected = vec![
            sentinel_unique
                .file_name()
                .expect("name")
                .to_string_lossy()
                .into_owned(),
            sentinel_named
                .file_name()
                .expect("name")
                .to_string_lossy()
                .into_owned(),
        ];
        expected.sort();

        let error = write_atomically_with_stage(&target, b"new bytes", |file, bytes| {
            use std::io::Write;
            if fail_sync {
                file.write_all(bytes)?;
                Err(std::io::Error::other("simulated sync failure"))
            } else {
                file.write_all(&bytes[..3])?;
                Err(std::io::Error::other("simulated write failure"))
            }
        })
        .expect_err("the stage step failed");
        assert!(
            error.to_string().contains("simulated"),
            "the injected failure is kept: {error}"
        );
        assert_eq!(
            std::fs::read(&target).expect("target"),
            b"original bytes",
            "a failed stage must not touch the target"
        );
        assert_eq!(
            staging_siblings(&dir, "note.txt"),
            expected,
            "only the failed write's own staging file is removed"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_staging_write_error_removes_only_its_own_staging_file() {
        failing_stage_test("stage-write-failure", false);
    }

    #[test]
    fn a_staging_sync_error_removes_only_its_own_staging_file() {
        failing_stage_test("stage-sync-failure", true);
    }
}
