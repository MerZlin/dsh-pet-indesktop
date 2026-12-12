//! `fs.search` and `fs.glob`: bounded traversal over the workspace.
//!
//! Design follows dim's
//! `crates/dim-agent-capabilities/src/workspace_tools/files/search.rs` (MIT,
//! Copyright the dim contributors; upstream checkout at
//! `D:/dsh-pet-4.5/research/upstream/dim`): an ignore-aware walk that
//! never descends into dependency or build directories, a hard result cap, and a
//! deadline. The part we tightened: a search that stops early must *say* it
//! stopped. Returning a prefix of the matches silently is worse than returning
//! nothing, because the model reads the absence of a match as evidence.

use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::{EffectClass, ErrorClass, Outcome, RiskLevel, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool,
    ToolContext, ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::CancelToken;

use crate::walk::relative_to;
use crate::{
    build_prepared, ensure_inside_workspace, normalize_tool_path, operation_id, resolve_physical,
};

pub const FS_SEARCH_VERSION: &str = "1";
pub const FS_GLOB_VERSION: &str = "1";

const DEFAULT_MAX_RESULTS: u64 = 200;
const MAX_RESULTS_CAP: u64 = 5_000;
const MAX_FILE_BYTES: u64 = 2 * 1024 * 1024;
const MAX_PATTERN_LEN: usize = 512;
const MAX_LINE_BYTES: usize = 500;
/// What `fs.search` waits when the caller does not say, and the most it will ever wait.
///
/// Two numbers, not one: a default that is also the ceiling means a caller cannot ask for
/// less, and a ceiling that is the default means a wide search holds a turn for a minute.
pub(crate) const DEFAULT_SEARCH_TIMEOUT_MS: u64 = 3_000;
pub(crate) const MAX_SEARCH_TIMEOUT_MS: u64 = 30_000;
/// The deadline `fs.glob` uses, and the only one it will ever use.
///
/// A file listing that cannot finish in five seconds is asking the wrong question, so there
/// is no parameter for it: `fs.glob` refuses `timeoutMs` rather than accept a number it
/// would not honour.
pub(crate) const GLOB_DEADLINE_MS: u64 = 5_000;
/// The code a call that ran out of time answers with.
pub(crate) const SEARCH_TIMEOUT_REASON: &str = "search_deadline_exceeded";
/// The code a glob that ran out of time answers with.
pub(crate) const GLOB_TIMEOUT_REASON: &str = "glob_deadline_exceeded";

// ---------------------------------------------------------------------------
// bounded walk
// ---------------------------------------------------------------------------

fn bounded_timeout(arguments: &Value, default_ms: u64) -> u64 {
    arguments
        .get("timeoutMs")
        .and_then(|value| value.as_u64())
        .unwrap_or(default_ms)
        .min(MAX_SEARCH_TIMEOUT_MS)
}

/// `fs.glob`'s deadline is its own, so an argument for it is refused rather than ignored.
///
/// Accepting `timeoutMs: 60000` and returning after five seconds would make the answer's own
/// report of its deadline untrue, and a caller that needs longer needs a narrower question.
fn refuse_glob_timeout(arguments: &Value) -> Result<(), ToolError> {
    match arguments.get("timeoutMs") {
        None | Some(Value::Null) => Ok(()),
        Some(value) => Err(ToolError::invalid_input(format!(
            "fs.glob has a fixed deadline of {GLOB_DEADLINE_MS} ms and takes no timeoutMs; it \
             was given {value}. A listing that cannot finish in {GLOB_DEADLINE_MS} ms needs a \
             narrower root or pattern, not a longer deadline."
        ))),
    }
}

fn bounded_max_results(arguments: &Value) -> (u64, bool) {
    match arguments.get("maxResults").and_then(|value| value.as_u64()) {
        Some(value) => (value.clamp(1, MAX_RESULTS_CAP), value > MAX_RESULTS_CAP),
        None => (DEFAULT_MAX_RESULTS, false),
    }
}

/// Resolves `root` and refuses one that lands outside the workspace.
///
/// The permission layer already scopes the call, but a read tool's target is a
/// *directory*, and the walk happens here: the fence has to be checked by the
/// code that walks, or a junction inside the workspace silently turns a search
/// into a read of the whole disk.
fn resolve_root(arguments: &Value, ctx: &ToolContext) -> Result<(String, PathBuf), ToolError> {
    let requested = match arguments.get("root") {
        None | Some(Value::Null) => pet_kernel::paths::display_path(&ctx.workspace_root),
        Some(Value::String(text)) => normalize_tool_path(text).map_err(|reason| {
            ToolError::invalid_input(format!(
                "root is not usable as a target: {reason}. Write an absolute path with forward \
                 slashes, for example D:/work (got {text:?})"
            ))
        })?,
        Some(_) => return Err(ToolError::invalid_input("root must be a string")),
    };
    let physical = resolve_physical(&requested);
    // Before the fence, because this is not a permission question: the open tier puts the
    // whole machine in reach and *still* must not answer with the first files of a disk.
    refuse_open_ended(&physical, ctx)?;
    ensure_inside_workspace(&requested, ctx)?;
    let path = PathBuf::from(&physical);
    if !path.is_dir() {
        return Err(ToolError::invalid_input(format!(
            "root {physical} is not a directory"
        )));
    }
    Ok((physical, path))
}

/// Whether this path is a filesystem root: `/`, or a drive such as `C:/`.
fn is_filesystem_root(physical: &str) -> bool {
    let trimmed = physical.trim_end_matches('/');
    trimmed.is_empty()
        || (trimmed.len() == 2 && trimmed.as_bytes()[1] == b':')
        || Path::new(physical).parent().is_none()
}

/// Why no search may start at this target, in one sentence, or `None` when it is fine.
///
/// Shared with `exec.run`'s heavy-search guard, so "a search of a disk" is one rule whether
/// it is asked for with `fs.search` or with `rg /`.
///
/// Three shapes, one reason each:
///
/// - **a filesystem root.** The answer would be "the first five thousand files of a disk",
///   which is worse than no answer because it looks like one.
/// - **the user's home directory** (or any directory that holds it). Everything a person
///   keeps is in there, and a search is not how it gets looked at.
/// - **a tree the walker itself will not enter** (`node_modules`, `target`, `.git`, …).
///   Allowing the target would answer "no matches" over a tree that was never looked at.
pub(crate) fn open_ended_reason(physical: &str, ctx: &ToolContext) -> Option<String> {
    if is_filesystem_root(physical) {
        return Some(format!(
            "{physical} is a filesystem root, and a search cannot start there: the answer \
             would be the first files of a disk rather than the ones you meant. Name the \
             directory, for example {physical}projects, and narrow the pattern or the glob \
             instead"
        ));
    }
    for variable in ["USERPROFILE", "HOME"] {
        let Ok(home) = std::env::var(variable) else {
            continue;
        };
        if home.trim().is_empty() {
            continue;
        }
        let normalized = normalize_tool_path(&home.replace('\\', "/")).unwrap_or(home.clone());
        let resolved = resolve_physical(&normalized);
        // `within_root(home, physical)`: the target *holds* the home directory. The other
        // direction — a target inside home, which is every ordinary project — is not this.
        if crate::within_root(&resolved, physical) {
            return Some(format!(
                "{physical} is the user's home directory or above it, and a search cannot \
                 start there. Name the project directory inside it instead"
            ));
        }
    }
    excluded_component(physical, ctx).map(|name| {
        format!(
            "{physical} is inside {name}, which this search never enters (dependency, build \
             and version-control trees are excluded while the tree is walked). Searching it \
             would answer \"no matches\" over a tree that was never looked at; name the \
             project directory instead"
        )
    })
}

/// The target-rejection table, as the tool refuses it.
fn refuse_open_ended(physical: &str, ctx: &ToolContext) -> Result<(), ToolError> {
    match open_ended_reason(physical, ctx) {
        Some(reason) => Err(ToolError::invalid_input(reason)),
        None => Ok(()),
    }
}

/// The first hard-excluded directory name on the way to this target, if there is one.
///
/// Inside the workspace every component below the root counts, because that is exactly how
/// the walker prunes. Outside it (the open tier) only the target's own last component does:
/// a workspace that merely *lives under* a directory called `build` must stay searchable.
fn excluded_component(physical: &str, ctx: &ToolContext) -> Option<String> {
    let workspace = resolve_physical(&pet_kernel::paths::display_path(&ctx.workspace_root));
    let workspace = workspace.trim_end_matches('/');
    let inside = crate::within_root(physical, workspace);
    let relative = if inside {
        physical
            .strip_prefix(workspace)
            .unwrap_or(physical)
            .trim_start_matches('/')
    } else {
        physical.rsplit('/').next().unwrap_or(physical)
    };
    relative
        .split('/')
        .find(|name| crate::walk::HARD_EXCLUDED_DIRS.contains(name))
        .map(str::to_string)
}

fn directory_observation(path: &str) -> TargetObservation {
    TargetObservation {
        normalized: path.to_string(),
        target_kind: pet_kernel::event::TargetKind::Directory,
        version_state: if Path::new(path).is_dir() {
            VersionState::Present
        } else {
            VersionState::Absent
        },
        version: None,
        object_identity: Some(format!("dir:{path}")),
    }
}

// ---------------------------------------------------------------------------
// scanning
// ---------------------------------------------------------------------------

/// Upper bound on the number of paths a single walk may collect. Reaching it is
/// reported, not hidden: the caller says "I did not look at everything".
const WALK_FILE_LIMIT: usize = 20_000;

#[derive(Default)]
pub(crate) struct Scan {
    pub lines: Vec<String>,
    pub matched_files: usize,
    pub files_scanned: usize,
    /// A file whose bytes are not text.
    pub files_binary: usize,
    /// A file larger than [`MAX_FILE_BYTES`], which is not searched.
    pub files_oversized: usize,
    /// A file that could not be opened or read at all — the only one of the three the
    /// caller may have to do something about.
    pub files_unreadable: usize,
    pub matches: usize,
    pub capped: bool,
    pub skipped_symlinks: usize,
    pub timed_out: bool,
    pub cancelled: bool,
    pub walk_truncated: bool,
    /// The answer filled its declared byte budget; matches after that were not looked for.
    pub budget_exhausted: bool,
    /// Places the walk could not read, with the reason.
    pub unreadable: Vec<(String, String)>,
    /// Ignore rules the root's own ignore files carry, and how many of those files exist.
    pub ignore_rules: u64,
    pub ignore_sources: usize,
    /// The walker itself could not be configured: nothing was walked, which is not "nothing
    /// is there".
    pub walk_setup_error: Option<String>,
}

fn shorten(line: &str) -> String {
    let line = line.trim_end_matches(['\r', '\n']);
    if line.chars().count() <= MAX_LINE_BYTES {
        return line.to_string();
    }
    let prefix: String = line.chars().take(MAX_LINE_BYTES).collect();
    format!("{prefix}…")
}

fn scan_search(
    root: &Path,
    pattern: &str,
    glob: Option<&str>,
    max_results: u64,
    budget_bytes: usize,
    deadline: Instant,
    cancel: &CancelToken,
) -> Scan {
    let walk = crate::walk::files(root, Some(deadline), cancel, WALK_FILE_LIMIT);
    let mut scan = Scan {
        skipped_symlinks: walk.skipped_symlinks,
        timed_out: walk.timed_out,
        cancelled: walk.cancelled,
        walk_truncated: walk.hit_file_limit,
        unreadable: walk.unreadable,
        ignore_rules: walk.ignore_rules,
        ignore_sources: walk.ignore_sources,
        walk_setup_error: walk.setup_error,
        ..Scan::default()
    };
    let mut budget = crate::AnswerBudget::new(budget_bytes);
    if scan.cancelled || scan.timed_out {
        return scan;
    }
    'files: for file in walk.files {
        if cancel.is_cancelled() {
            scan.cancelled = true;
            break;
        }
        if Instant::now() >= deadline {
            scan.timed_out = true;
            break;
        }
        let relative = relative_to(root, &file);
        if let Some(glob) = glob {
            if !path_matches(glob, &relative) {
                continue;
            }
        }
        match std::fs::metadata(&file) {
            Ok(meta) if meta.len() > MAX_FILE_BYTES => {
                scan.files_oversized += 1;
                continue;
            }
            // A file whose metadata cannot be read is not a file that is too big.
            Err(_) => {
                scan.files_unreadable += 1;
                continue;
            }
            Ok(_) => {}
        }
        let bytes = match std::fs::read(&file) {
            Ok(bytes) => bytes,
            Err(_) => {
                scan.files_unreadable += 1;
                continue;
            }
        };
        let text = match String::from_utf8(bytes) {
            Ok(text) => text,
            Err(_) => {
                // A binary file is not silently half-searched: it is counted as
                // binary and the summary says how many.
                scan.files_binary += 1;
                continue;
            }
        };
        scan.files_scanned += 1;
        let mut found_in_file = false;
        for (index, line) in text.lines().enumerate() {
            if line.contains(pattern) {
                let rendered = format!("{relative}:{}:{}", index + 1, shorten(line));
                if !budget.take(&rendered) {
                    // The answer is full: matches past this point were not looked for, and
                    // the answer says so instead of quietly growing past its own ceiling.
                    scan.budget_exhausted = true;
                    if found_in_file {
                        scan.matched_files += 1;
                    }
                    break 'files;
                }
                found_in_file = true;
                scan.matches += 1;
                scan.lines.push(rendered);
                if scan.matches as u64 >= max_results {
                    // The file this match is in is part of the answer: counting it after
                    // the loop would make a cap of one report "1 match in 0 file(s)".
                    scan.matched_files += 1;
                    scan.capped = true;
                    break 'files;
                }
            }
        }
        if found_in_file {
            scan.matched_files += 1;
        }
    }
    scan
}

fn scan_glob(
    root: &Path,
    pattern: &str,
    max_results: u64,
    budget_bytes: usize,
    deadline: Instant,
    cancel: &CancelToken,
) -> Scan {
    let walk = crate::walk::files(root, Some(deadline), cancel, WALK_FILE_LIMIT);
    let mut scan = Scan {
        skipped_symlinks: walk.skipped_symlinks,
        timed_out: walk.timed_out,
        cancelled: walk.cancelled,
        walk_truncated: walk.hit_file_limit,
        unreadable: walk.unreadable,
        ignore_rules: walk.ignore_rules,
        ignore_sources: walk.ignore_sources,
        walk_setup_error: walk.setup_error,
        ..Scan::default()
    };
    if scan.cancelled || scan.timed_out {
        return scan;
    }
    let mut budget = crate::AnswerBudget::new(budget_bytes);
    for file in walk.files {
        if cancel.is_cancelled() {
            scan.cancelled = true;
            break;
        }
        if Instant::now() >= deadline {
            scan.timed_out = true;
            break;
        }
        let relative = relative_to(root, &file);
        if path_matches(pattern, &relative) {
            if !budget.take(&relative) {
                // The answer is full: nothing past this point was looked for, and the
                // answer says so rather than growing past the ceiling it declared.
                scan.budget_exhausted = true;
                break;
            }
            scan.matches += 1;
            scan.lines.push(relative);
            if scan.matches as u64 >= max_results {
                scan.capped = true;
                break;
            }
        }
    }
    scan
}

/// A pattern with a separator matches the path relative to the search root; a
/// bare file name (the common `*.rs`) matches the name only, so it does not
/// silently mean "at the top level".
pub(crate) fn path_matches(pattern: &str, relative: &str) -> bool {
    if pattern.contains('/') {
        glob_match(pattern, relative)
    } else {
        let name = relative.rsplit('/').next().unwrap_or(relative);
        glob_match(pattern, name)
    }
}

fn failed(execution: ToolExecution) -> ToolExecution {
    ToolExecution {
        execution_quiescent: true,
        side_effect_started: false,
        details: None,
        ..execution
    }
}

/// What the walk could not look at, named one by one.
///
/// An answer over a tree the walk could not read is not a complete list of that tree, so
/// the places are listed with their reason rather than dropped: "no match under this
/// root" is evidence the model acts on.
fn unreadable_note(places: &[(String, String)]) -> String {
    if places.is_empty() {
        return String::new();
    }
    let named: Vec<String> = places
        .iter()
        .map(|(path, reason)| format!("{path} ({reason})"))
        .collect();
    format!(
        "; {} place(s) could not be read, so this answer covers a partial tree: {}",
        places.len(),
        named.join(", ")
    )
}

/// What the project's own ignore files mean for this answer.
///
/// Two different facts, said as two: ignore files exist and were honoured (so the tree that
/// was searched is smaller than the tree on disk *by the project's own definition*), and
/// nothing about them is a guess of ours.
fn ignore_note(rules: u64, sources: usize) -> String {
    if rules == 0 {
        return String::new();
    }
    format!(
        "; {rules} ignore rule(s) from {sources} ignore file(s) at the root were honoured, so \
         what they name (.gitignore/.ignore/.rgignore) was not searched"
    )
}

/// A walker that could not be configured looked at nothing, and nothing is not an empty tree.
fn setup_error_execution(message: &str) -> ToolExecution {
    let mut execution = ToolExecution::succeeded(
        format!("the file walker could not be configured: {message}"),
        Vec::new(),
    );
    execution.outcome = Outcome::Failed;
    execution.error_class = Some(ErrorClass::InternalError);
    failed(execution)
}

/// What a stop that ran out of time leaves behind, as a code rather than as prose.
///
/// `error_class: Timeout` already says "not finished in time"; this says *which* deadline,
/// because "the tree is bigger than three seconds" and "the call was refused" want different
/// next moves. Prose in the summary is for the model; the code is for the caller that has to
/// branch.
fn timeout_details(reason: &str, deadline_ms: u64, scanned: usize, matches: usize) -> Value {
    json!({
        "reason": reason,
        "deadlineMs": deadline_ms,
        "scannedFiles": scanned,
        "matches": matches,
    })
}

fn search_execution(
    scan: Scan,
    root: &str,
    max_results: u64,
    timeout_ms: u64,
    budget_bytes: usize,
) -> ToolExecution {
    if let Some(message) = &scan.walk_setup_error {
        return setup_error_execution(message);
    }
    let mut lines = scan.lines.clone();
    if scan.capped {
        lines.push(format!(
            "[truncated: reached maxResults={max_results}; raise maxResults (ceiling \
             {MAX_RESULTS_CAP}) or narrow the root or the pattern to see the rest]"
        ));
    }
    if scan.budget_exhausted {
        lines.push(format!(
            "[truncated: the answer reached its {budget_bytes} byte(s) budget after {} \
             match(es); narrow the pattern, the root or the glob to see the rest]",
            scan.matches
        ));
    }
    if scan.walk_truncated {
        lines.push(format!(
            "[truncated: stopped walking after {WALK_FILE_LIMIT} files; narrow the root to see \
             the rest]"
        ));
    }
    if scan.timed_out {
        lines.push(format!(
            "[timeout after {timeout_ms}ms: results incomplete]"
        ));
    }
    if scan.cancelled {
        lines.push("[cancelled: results incomplete]".to_string());
    }
    let output = lines.join("\n").into_bytes();
    let mut skipped = String::new();
    if scan.files_binary > 0 {
        skipped.push_str(&format!(", {} binary", scan.files_binary));
    }
    if scan.files_oversized > 0 {
        skipped.push_str(&format!(", {} oversized", scan.files_oversized));
    }
    if scan.files_unreadable > 0 {
        skipped.push_str(&format!(", {} unreadable", scan.files_unreadable));
    }
    if !skipped.is_empty() {
        // Three different facts, three different numbers: a binary file needs nothing
        // from the caller, an oversized one may need a narrower search, and an unreadable
        // one may need a closed program reopened.
        skipped = format!("; file(s) not searched:{skipped}");
    }
    let ignored = ignore_note(scan.ignore_rules, scan.ignore_sources);
    if scan.cancelled {
        let mut execution = ToolExecution::succeeded(
            format!(
                "cancelled after {} file(s); {} match(es) before the stop{skipped}{unreadable}",
                scan.files_scanned,
                scan.matches,
                unreadable = unreadable_note(&scan.unreadable)
            ),
            output,
        );
        execution.outcome = Outcome::CancelledQuiescent;
        execution.error_class = Some(ErrorClass::Cancelled);
        execution.truncated = true;
        execution.execution_quiescent = true;
        execution.side_effect_started = false;
        return execution;
    }
    if scan.timed_out {
        let mut execution = failed(ToolExecution::succeeded(
            format!(
                "search timed out after {timeout_ms}ms: scanned {} file(s), {} match(es); \
                 results incomplete{skipped}{ignored}{unreadable}",
                scan.files_scanned,
                scan.matches,
                unreadable = unreadable_note(&scan.unreadable)
            ),
            output,
        ));
        execution.outcome = Outcome::Failed;
        execution.error_class = Some(ErrorClass::Timeout);
        execution.truncated = true;
        execution.details = Some(timeout_details(
            SEARCH_TIMEOUT_REASON,
            timeout_ms,
            scan.files_scanned,
            scan.matches,
        ));
        return execution;
    }
    let mut execution = ToolExecution::succeeded(
        format!(
            "{} match(es) in {} file(s) under {root}{skipped}{ignored}",
            scan.matches, scan.matched_files
        ),
        output,
    );
    if scan.skipped_symlinks > 0 {
        // A symlink can point outside the fence, so it is never followed; the
        // count is reported instead of quietly searching less than was asked.
        execution.summary.push_str(&format!(
            "; {} symlink(s) skipped because a link may point outside the workspace",
            scan.skipped_symlinks
        ));
    }
    execution.truncated =
        scan.capped || scan.walk_truncated || scan.budget_exhausted || !scan.unreadable.is_empty();
    if scan.capped {
        execution.summary.push_str(&format!(
            "; truncated at maxResults={max_results}, so more matches exist: raise maxResults \
             (ceiling {MAX_RESULTS_CAP}) or narrow the root or the pattern"
        ));
    }
    if scan.budget_exhausted {
        execution.summary.push_str(&format!(
            "; the answer reached its {budget_bytes} byte(s) budget after {} match(es): narrow \
             the pattern, the root or the glob to see the rest",
            scan.matches
        ));
    }
    if scan.walk_truncated {
        execution.summary.push_str(&format!(
            "; the walk stopped after {WALK_FILE_LIMIT} files: narrow the root to see the rest"
        ));
    }
    execution
        .summary
        .push_str(&unreadable_note(&scan.unreadable));
    failed(execution)
}

fn glob_execution(
    scan: Scan,
    root: &str,
    max_results: u64,
    budget_bytes: usize,
    timeout_ms: u64,
) -> ToolExecution {
    if let Some(message) = &scan.walk_setup_error {
        return setup_error_execution(message);
    }
    if scan.cancelled {
        let mut execution = ToolExecution::succeeded(
            format!(
                "cancelled after {} file(s); {} path(s) matched before the stop",
                scan.files_scanned, scan.matches
            ),
            Vec::new(),
        );
        execution.outcome = Outcome::CancelledQuiescent;
        execution.error_class = Some(ErrorClass::Cancelled);
        execution.truncated = true;
        return failed(execution);
    }
    if scan.timed_out {
        let mut execution = failed(ToolExecution::succeeded(
            format!(
                "glob timed out after {timeout_ms}ms: results incomplete under {root}. The \
                 deadline is fixed; narrow the root or the pattern"
            ),
            scan.lines.join("\n").into_bytes(),
        ));
        execution.outcome = Outcome::Failed;
        execution.error_class = Some(ErrorClass::Timeout);
        execution.truncated = true;
        execution.details = Some(timeout_details(
            GLOB_TIMEOUT_REASON,
            timeout_ms,
            scan.files_scanned,
            scan.matches,
        ));
        return execution;
    }
    let mut execution = ToolExecution::succeeded(
        format!(
            "{} path(s) under {root}{}",
            scan.matches,
            ignore_note(scan.ignore_rules, scan.ignore_sources)
        ),
        scan.lines.join("\n").into_bytes(),
    );
    execution.truncated =
        scan.capped || scan.walk_truncated || scan.budget_exhausted || !scan.unreadable.is_empty();
    if scan.capped {
        execution.summary.push_str(&format!(
            "; truncated at maxResults={max_results}, so more paths exist: raise maxResults \
             (ceiling {MAX_RESULTS_CAP}) or narrow the root or the pattern"
        ));
    }
    if scan.budget_exhausted {
        execution.summary.push_str(&format!(
            "; the answer reached its {budget_bytes} byte(s) budget after {} path(s): narrow \
             the pattern or the root to see the rest",
            scan.matches
        ));
    }
    execution
        .summary
        .push_str(&unreadable_note(&scan.unreadable));
    failed(execution)
}

fn pattern_of(prepared: &PreparedCall) -> String {
    prepared
        .arguments
        .get("pattern")
        .and_then(|value| value.as_str())
        .unwrap_or_default()
        .to_string()
}

// ---------------------------------------------------------------------------
// fs.search
// ---------------------------------------------------------------------------

pub struct FsSearch;

impl Tool for FsSearch {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "fs.search".to_string(),
            implementation_version: FS_SEARCH_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: MAX_SEARCH_TIMEOUT_MS,
            max_output_bytes: pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES
                as u64,
            approval_requirement: ApprovalRequirement::None,
            description: "Search the workspace for a literal text pattern and return \
                          path:line:text. Dependency and build directories are skipped; \
                          the result cap, the answer's byte budget and the deadline are \
                          reported, never applied silently."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["pattern"],
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Literal text to find (not a regular expression)."
                    },
                    "root": {
                        "type": "string",
                        "description": "Absolute directory to search. Defaults to the \
                                        workspace; must be inside it."
                    },
                    "glob": {
                        "type": "string",
                        "description": "Optional path filter, for example **/*.rs."
                    },
                    "maxResults": {
                        "type": "integer",
                        "description": "Stop after this many matches (default 200)."
                    },
                    "timeoutMs": {
                        "type": "integer",
                        "description": "Deadline for the whole search: default 3000 ms, at \
                                        most 30000 ms. A longer value is capped, not honoured."
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let pattern = arguments
            .get("pattern")
            .and_then(|value| value.as_str())
            .ok_or_else(|| ToolError::invalid_input("pattern must be a string"))?;
        if pattern.is_empty() {
            return Err(ToolError::invalid_input(
                "pattern must not be empty; an empty pattern matches every line",
            ));
        }
        if pattern.chars().count() > MAX_PATTERN_LEN {
            return Err(ToolError::invalid_input(format!(
                "pattern is longer than {MAX_PATTERN_LEN} characters"
            )));
        }
        if let Some(glob) = arguments.get("glob") {
            let glob = glob
                .as_str()
                .ok_or_else(|| ToolError::invalid_input("glob must be a string"))?;
            validate_glob(glob)?;
        }
        let (root, _) = resolve_root(arguments, ctx)?;
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            directory_observation(&root),
            None,
        )
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let Some(observation) = &prepared.observation else {
            return Ok(RecheckOutcome::mismatch(
                pet_kernel::ports::MismatchClass::PathReplaced,
            ));
        };
        let exists = Path::new(&observation.normalized).is_dir();
        Ok(RecheckOutcome {
            matched: exists,
            mismatch_class: if exists {
                None
            } else {
                Some(pet_kernel::ports::MismatchClass::TargetRemoved)
            },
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
            let root = PathBuf::from(&observation.normalized);
            let pattern = pattern_of(prepared);
            let glob = prepared
                .arguments
                .get("glob")
                .and_then(|value| value.as_str())
                .map(str::to_string);
            let (max_results, _) = bounded_max_results(&prepared.arguments);
            let timeout_ms = bounded_timeout(&prepared.arguments, DEFAULT_SEARCH_TIMEOUT_MS);
            let budget_bytes = self.descriptor().max_output_bytes as usize;
            let root_text = observation.normalized.clone();
            let cancel_for_task = cancel.clone();
            let joined = tokio::task::spawn_blocking(move || {
                let deadline = Instant::now() + Duration::from_millis(timeout_ms);
                let scan = scan_search(
                    &root,
                    &pattern,
                    glob.as_deref(),
                    max_results,
                    budget_bytes,
                    deadline,
                    &cancel_for_task,
                );
                search_execution(scan, &root_text, max_results, timeout_ms, budget_bytes)
            })
            .await;
            match joined {
                Ok(execution) => execution,
                Err(error) => ToolExecution::not_started(
                    ErrorClass::InternalError,
                    format!("the search worker died: {error}"),
                ),
            }
        })
    }
}

// ---------------------------------------------------------------------------
// fs.glob
// ---------------------------------------------------------------------------

pub struct FsGlob;

impl Tool for FsGlob {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "fs.glob".to_string(),
            implementation_version: FS_GLOB_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: GLOB_DEADLINE_MS,
            max_output_bytes: pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES
                as u64,
            approval_requirement: ApprovalRequirement::None,
            description: "List file paths inside the workspace that match a glob pattern \
                          (*, ?, **, character classes). Dependency and build directories \
                          are skipped; an answer that hits its result cap or its byte budget \
                          says so."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["pattern"],
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Glob pattern. A pattern without '/' matches the file \
                                        name; one with '/' matches the path relative to root."
                    },
                    "root": {
                        "type": "string",
                        "description": "Absolute directory to search. Defaults to the \
                                        workspace; must be inside it."
                    },
                    "maxResults": {
                        "type": "integer",
                        "description": "Stop after this many paths (default 200)."
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let pattern = arguments
            .get("pattern")
            .and_then(|value| value.as_str())
            .ok_or_else(|| ToolError::invalid_input("pattern must be a string"))?;
        refuse_glob_timeout(arguments)?;
        validate_glob(pattern)?;
        let (root, _) = resolve_root(arguments, ctx)?;
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            directory_observation(&root),
            None,
        )
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let Some(observation) = &prepared.observation else {
            return Ok(RecheckOutcome::mismatch(
                pet_kernel::ports::MismatchClass::PathReplaced,
            ));
        };
        let exists = Path::new(&observation.normalized).is_dir();
        Ok(RecheckOutcome {
            matched: exists,
            mismatch_class: if exists {
                None
            } else {
                Some(pet_kernel::ports::MismatchClass::TargetRemoved)
            },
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
            let root = PathBuf::from(&observation.normalized);
            let pattern = pattern_of(prepared);
            let (max_results, _) = bounded_max_results(&prepared.arguments);
            let timeout_ms = GLOB_DEADLINE_MS;
            let budget_bytes = self.descriptor().max_output_bytes as usize;
            let root_text = observation.normalized.clone();
            let cancel_for_task = cancel.clone();
            let joined = tokio::task::spawn_blocking(move || {
                let deadline = Instant::now() + Duration::from_millis(timeout_ms);
                let scan = scan_glob(
                    &root,
                    &pattern,
                    max_results,
                    budget_bytes,
                    deadline,
                    &cancel_for_task,
                );
                glob_execution(scan, &root_text, max_results, budget_bytes, timeout_ms)
            })
            .await;
            match joined {
                Ok(execution) => execution,
                Err(error) => ToolExecution::not_started(
                    ErrorClass::InternalError,
                    format!("the glob worker died: {error}"),
                ),
            }
        })
    }
}

// ---------------------------------------------------------------------------
// glob matching
// ---------------------------------------------------------------------------

pub(crate) fn validate_glob(pattern: &str) -> Result<(), ToolError> {
    if pattern.is_empty() {
        return Err(ToolError::invalid_input("pattern must not be empty"));
    }
    if pattern.chars().count() > MAX_PATTERN_LEN {
        return Err(ToolError::invalid_input(format!(
            "pattern is longer than {MAX_PATTERN_LEN} characters"
        )));
    }
    let characters: Vec<char> = pattern.chars().collect();
    let mut index = 0;
    while index < characters.len() {
        match characters[index] {
            '[' => {
                let mut end = index + 1;
                if end < characters.len() && (characters[end] == '!' || characters[end] == '^') {
                    end += 1;
                }
                if end < characters.len() && characters[end] == ']' {
                    end += 1;
                }
                while end < characters.len() && characters[end] != ']' {
                    end += 1;
                }
                if end >= characters.len() {
                    return Err(ToolError::invalid_input(format!(
                        "pattern {pattern:?} has an unterminated character class"
                    )));
                }
                index = end + 1;
            }
            _ => index += 1,
        }
    }
    Ok(())
}

fn class_matches(class: &[char], character: char) -> bool {
    class.contains(&character)
}

/// Glob match over the whole string: `*` stops at `/`, `**` crosses it, `?` is one
/// non-separator character, `[abc]` / `[a-z]` / `[!abc]` are character classes.
pub(crate) fn glob_match(pattern: &str, text: &str) -> bool {
    let pattern: Vec<char> = pattern.chars().collect();
    let text: Vec<char> = text.chars().collect();
    let mut memo = std::collections::HashMap::new();
    matches_at(&pattern, &text, 0, 0, &mut memo)
}

fn matches_at(
    pattern: &[char],
    text: &[char],
    pi: usize,
    ti: usize,
    memo: &mut std::collections::HashMap<(usize, usize), bool>,
) -> bool {
    if let Some(known) = memo.get(&(pi, ti)) {
        return *known;
    }
    let answer = if pi == pattern.len() {
        ti == text.len()
    } else {
        match pattern[pi] {
            '*' => {
                let double = pi + 1 < pattern.len() && pattern[pi + 1] == '*';
                if double {
                    // `**/` may also match zero directories: `a/**/b` matches `a/b`.
                    if pi + 2 < pattern.len() && pattern[pi + 2] == '/' {
                        if matches_at(pattern, text, pi + 3, ti, memo) {
                            true
                        } else {
                            expand_star(pattern, text, pi + 2, ti, memo, true)
                        }
                    } else {
                        expand_star(pattern, text, pi + 2, ti, memo, true)
                    }
                } else {
                    expand_star(pattern, text, pi + 1, ti, memo, false)
                }
            }
            '?' => {
                ti < text.len()
                    && text[ti] != '/'
                    && matches_at(pattern, text, pi + 1, ti + 1, memo)
            }
            '[' => {
                let mut end = pi + 1;
                let negated = end < pattern.len() && (pattern[end] == '!' || pattern[end] == '^');
                if negated {
                    end += 1;
                }
                let class_start = end;
                if end < pattern.len() && pattern[end] == ']' {
                    end += 1;
                }
                while end < pattern.len() && pattern[end] != ']' {
                    end += 1;
                }
                if end >= pattern.len() {
                    false
                } else {
                    let mut members: Vec<char> = Vec::new();
                    let mut cursor = class_start;
                    let class = &pattern[class_start..end];
                    while cursor < end {
                        if cursor + 2 < end && pattern[cursor + 1] == '-' {
                            let (low, high) = (pattern[cursor], pattern[cursor + 2]);
                            let character = text.get(ti).copied().unwrap_or('\0');
                            if character >= low && character <= high {
                                members.push(character);
                            }
                            cursor += 3;
                        } else {
                            members.push(pattern[cursor]);
                            cursor += 1;
                        }
                    }
                    let hit = ti < text.len()
                        && text[ti] != '/'
                        && class_matches(&members, text[ti]) != negated;
                    let _ = class;
                    hit && matches_at(pattern, text, end + 1, ti + 1, memo)
                }
            }
            literal => {
                ti < text.len()
                    && text[ti] == literal
                    && matches_at(pattern, text, pi + 1, ti + 1, memo)
            }
        }
    };
    memo.insert((pi, ti), answer);
    answer
}

fn expand_star(
    pattern: &[char],
    text: &[char],
    rest: usize,
    ti: usize,
    memo: &mut std::collections::HashMap<(usize, usize), bool>,
    cross_separator: bool,
) -> bool {
    let mut cursor = ti;
    loop {
        if matches_at(pattern, text, rest, cursor, memo) {
            return true;
        }
        if cursor >= text.len() {
            return false;
        }
        if !cross_separator && text[cursor] == '/' {
            return false;
        }
        cursor += 1;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_support::{context, normalized, temp_dir, write_file};
    use crate::CancelToken;

    fn run_search(args: Value, ctx: &ToolContext, cancel: CancelToken) -> ToolExecution {
        let tool = FsSearch;
        let prepared = tool.prepare(&args, ctx).expect("prepare");
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime")
            .block_on(tool.execute(&prepared, ctx.clone(), cancel))
    }

    fn run_glob(args: Value, ctx: &ToolContext) -> ToolExecution {
        let tool = FsGlob;
        let prepared = tool.prepare(&args, ctx).expect("prepare");
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime")
            .block_on(tool.execute(&prepared, ctx.clone(), CancelToken::new()))
    }

    fn output_text(execution: &ToolExecution) -> String {
        String::from_utf8_lossy(execution.output.as_deref().unwrap_or_default()).to_string()
    }

    /// The tier that puts the whole machine in reach. Built explicitly, because the shared
    /// helper deliberately makes a fenced context the default.
    fn open_context(root: &Path, operation: &str) -> ToolContext {
        let mut ctx = context(root, operation);
        ctx.outside_workspace = true;
        ctx
    }

    fn planted_tree(root: &Path) {
        write_file(&root.join("keep.txt"), "alpha\nbeta needle here\n");
        write_file(&root.join("src/nested/deep.txt"), "needle deep\n");
        for excluded in crate::walk::HARD_EXCLUDED_DIRS {
            write_file(&root.join(excluded).join("noise.txt"), "needle noise\n");
        }
        write_file(&root.join("binary.bin"), "");
    }

    #[test]
    fn search_reports_file_line_and_text_and_skips_noise_directories() {
        let dir = temp_dir("search-basic");
        planted_tree(&dir);
        std::fs::write(dir.join("binary.bin"), [0xff_u8, 0xfe, b'x']).expect("binary");
        let ctx = context(&dir, "operation:search");
        let execution = run_search(
            json!({"pattern": "needle", "root": normalized(&dir)}),
            &ctx,
            CancelToken::new(),
        );
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let text = output_text(&execution);
        assert!(
            text.contains("keep.txt:2:beta needle here"),
            "expected file:line:text, got {text:?}"
        );
        assert!(
            text.contains("src/nested/deep.txt:1:needle deep"),
            "got {text:?}"
        );
        for excluded in crate::walk::HARD_EXCLUDED_DIRS {
            assert!(
                !text.contains(&format!("{excluded}/noise.txt")),
                "{excluded} must not be searched, got {text:?}"
            );
        }
        assert!(!execution.truncated, "{}", execution.summary);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn search_honours_its_glob_filter() {
        let dir = temp_dir("search-glob");
        write_file(
            &dir.join("keep.txt"),
            "needle
",
        );
        write_file(
            &dir.join("skip.rs"),
            "needle
",
        );
        write_file(
            &dir.join("src/deep.txt"),
            "needle deep
",
        );
        let ctx = context(&dir, "operation:search");
        let execution = run_search(
            json!({"pattern": "needle", "root": normalized(&dir), "glob": "**/*.txt"}),
            &ctx,
            CancelToken::new(),
        );
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let text = output_text(&execution);
        assert!(text.contains("keep.txt:1:needle"), "got {text:?}");
        assert!(text.contains("src/deep.txt:1:needle deep"), "got {text:?}");
        assert!(
            !text.contains("skip.rs"),
            "the glob filter must exclude it: {text:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn search_reports_the_result_cap_instead_of_truncating_silently() {
        let dir = temp_dir("search-cap");
        for index in 0..5 {
            write_file(
                &dir.join(format!("file{index}.txt")),
                "needle one\nneedle two\n",
            );
        }
        let ctx = context(&dir, "operation:search");
        let execution = run_search(
            json!({"pattern": "needle", "root": normalized(&dir), "maxResults": 3}),
            &ctx,
            CancelToken::new(),
        );
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let text = output_text(&execution);
        let matches = text.lines().filter(|line| line.contains(":needle")).count();
        assert_eq!(matches, 3, "got {text:?}");
        assert!(execution.truncated, "a capped result must be flagged");
        assert!(
            execution.summary.contains("maxResults"),
            "the summary must name the cap, got {:?}",
            execution.summary
        );
        assert!(
            text.contains("truncated"),
            "the output must carry the truncation marker, got {text:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The file a match landed in is a fact of the answer: a cap of one used to report
    /// "1 match(es) in 0 file(s)", because the counter was incremented after the loop the
    /// cap broke out of.
    #[test]
    fn search_counts_the_file_its_last_match_is_in() {
        let dir = temp_dir("search-cap-files");
        write_file(
            &dir.join("only.txt"),
            "needle one\nneedle two\nneedle three\n",
        );
        let ctx = context(&dir, "operation:search");
        let execution = run_search(
            json!({"pattern": "needle", "root": normalized(&dir), "maxResults": 1}),
            &ctx,
            CancelToken::new(),
        );
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        assert!(
            execution.summary.contains("1 match(es) in 1 file(s)"),
            "the file the stopping match was found in must be counted: {:?}",
            execution.summary
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// "binary or oversized" was one bucket for three different facts: a file whose bytes
    /// are not text, a file too large to search, and a file that could not be opened at
    /// all. Only the third is something the caller may have to act on.
    #[cfg(windows)]
    #[test]
    fn search_separates_unreadable_files_from_binary_and_oversized_ones() {
        use std::os::windows::fs::OpenOptionsExt;
        let dir = temp_dir("search-skips");
        write_file(&dir.join("readable.txt"), "needle here\n");
        write_file(&dir.join("notes.bin"), "");
        std::fs::write(dir.join("notes.bin"), [0xff_u8, 0xfe, b'x']).expect("binary");
        let oversized = dir.join("wide.txt");
        std::fs::write(&oversized, vec![b'a'; (MAX_FILE_BYTES as usize) + 16])
            .expect("oversized file");
        let locked = dir.join("locked.txt");
        write_file(&locked, "needle in a file nobody may open\n");
        // An exclusive handle is what another program holding the file looks like.
        let held = std::fs::OpenOptions::new()
            .read(true)
            .share_mode(0)
            .open(&locked)
            .expect("hold the file");
        let ctx = context(&dir, "operation:search");
        let execution = run_search(
            json!({"pattern": "needle", "root": normalized(&dir)}),
            &ctx,
            CancelToken::new(),
        );
        drop(held);
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let summary = &execution.summary;
        assert!(
            summary.contains("1 unreadable"),
            "the unreadable file must be counted as unreadable: {summary:?}"
        );
        assert!(
            summary.contains("1 oversized") && summary.contains("1 binary"),
            "binary and oversized are their own facts: {summary:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A directory that cannot be read is not an absent one: the walk used to `continue`
    /// and the answer then read as a complete list of a tree it never looked at.
    #[cfg(windows)]
    #[test]
    fn search_says_which_directory_it_could_not_read() {
        use std::os::windows::fs::OpenOptionsExt;
        let dir = temp_dir("search-dir-error");
        write_file(&dir.join("top.txt"), "needle at the top\n");
        write_file(&dir.join("closed/inner.txt"), "needle inside\n");
        let held = std::fs::OpenOptions::new()
            .read(true)
            .share_mode(0)
            .custom_flags(0x0200_0000) // FILE_FLAG_BACKUP_SEMANTICS: open a directory
            .open(dir.join("closed"))
            .expect("hold the directory");
        let ctx = context(&dir, "operation:search");
        let execution = run_search(
            json!({"pattern": "needle", "root": normalized(&dir)}),
            &ctx,
            CancelToken::new(),
        );
        drop(held);
        let summary = &execution.summary;
        // The count stays: "a place nobody could read" and "one place nobody could read" are
        // different answers, and the wording names places rather than only directories now
        // that the walker reports what it could not read wherever it failed.
        assert!(
            summary.contains("1 place(s) could not be read"),
            "the unreadable place must be counted and reported: {summary:?}"
        );
        assert!(
            summary.contains("closed"),
            "the answer must name the directory it could not read: {summary:?}"
        );
        assert!(
            execution.truncated,
            "an answer over a partial tree is not a complete answer: {summary:?}"
        );
        let text = output_text(&execution);
        assert!(text.contains("top.txt:1"), "got {text:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn search_reports_a_timeout_as_a_failure_not_as_a_complete_answer() {
        let dir = temp_dir("search-timeout");
        for index in 0..200 {
            write_file(&dir.join(format!("f{index}.txt")), "needle\n");
        }
        let ctx = context(&dir, "operation:search");
        let started = Instant::now();
        let execution = run_search(
            json!({"pattern": "needle", "root": normalized(&dir), "timeoutMs": 0}),
            &ctx,
            CancelToken::new(),
        );
        assert!(
            started.elapsed() < Duration::from_secs(5),
            "the deadline must be honoured"
        );
        assert_eq!(execution.outcome, Outcome::Failed);
        assert_eq!(execution.error_class, Some(ErrorClass::Timeout));
        assert!(execution.truncated, "a partial scan must be flagged");
        assert!(
            execution.summary.contains("timed out"),
            "got {:?}",
            execution.summary
        );
        assert!(
            execution.execution_quiescent,
            "the walk stopped, it is not still running"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn search_refuses_a_root_outside_the_workspace() {
        let dir = temp_dir("search-fence");
        let outside = temp_dir("search-fence-outside");
        write_file(&outside.join("secret.txt"), "needle\n");
        let ctx = context(&dir, "operation:search");
        let error = FsSearch
            .prepare(
                &json!({"pattern": "needle", "root": normalized(&outside)}),
                &ctx,
            )
            .expect_err("an outside root must be refused before the walk");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(
            error.message.contains("outside the workspace"),
            "got {:?}",
            error.message
        );
        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::remove_dir_all(&outside);
    }

    #[test]
    fn search_refuses_to_start_when_already_cancelled() {
        let dir = temp_dir("search-cancel");
        planted_tree(&dir);
        let ctx = context(&dir, "operation:search");
        let cancel = CancelToken::new();
        cancel.cancel("test", "turn");
        let execution = run_search(
            json!({"pattern": "needle", "root": normalized(&dir)}),
            &ctx,
            cancel,
        );
        assert_eq!(execution.outcome, Outcome::NotStarted);
        assert_eq!(execution.error_class, Some(ErrorClass::Cancelled));
        assert!(execution.execution_quiescent);
        assert!(!execution.side_effect_started);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn the_walk_stops_at_a_cancel_rather_than_finishing_the_tree() {
        let dir = temp_dir("search-cancel-walk");
        for index in 0..50 {
            write_file(&dir.join(format!("f{index}.txt")), "needle\n");
        }
        let cancel = CancelToken::new();
        cancel.cancel("test", "turn");
        let scan = scan_search(
            &dir,
            "needle",
            None,
            100,
            32 * 1024,
            Instant::now() + Duration::from_secs(30),
            &cancel,
        );
        assert!(scan.cancelled, "the walk must observe the cancel");
        assert!(
            scan.lines.is_empty(),
            "nothing may be reported after a cancel"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn search_refuses_an_empty_pattern() {
        let dir = temp_dir("search-empty");
        let ctx = context(&dir, "operation:search");
        let error = FsSearch
            .prepare(&json!({"pattern": "", "root": normalized(&dir)}), &ctx)
            .expect_err("an empty pattern matches everything");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn glob_matches_paths_and_skips_noise_directories() {
        let dir = temp_dir("glob-basic");
        write_file(&dir.join("src/a.rs"), "x");
        write_file(&dir.join("src/nested/b.rs"), "x");
        write_file(&dir.join("tests/c.rs"), "x");
        write_file(&dir.join("target/d.rs"), "x");
        write_file(&dir.join("top.txt"), "x");
        let ctx = context(&dir, "operation:glob");
        let execution = run_glob(
            json!({"pattern": "**/*.rs", "root": normalized(&dir)}),
            &ctx,
        );
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let text = output_text(&execution);
        assert!(text.contains("src/a.rs"), "got {text:?}");
        assert!(text.contains("src/nested/b.rs"), "got {text:?}");
        assert!(text.contains("tests/c.rs"), "got {text:?}");
        assert!(!text.contains("target/d.rs"), "got {text:?}");
        assert!(!text.contains("top.txt"), "got {text:?}");

        let basename_only = run_glob(json!({"pattern": "*.txt", "root": normalized(&dir)}), &ctx);
        let basename_text = output_text(&basename_only);
        assert!(basename_text.contains("top.txt"), "got {basename_text:?}");
        assert!(!basename_text.contains("a.rs"), "got {basename_text:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn glob_reports_its_cap() {
        let dir = temp_dir("glob-cap");
        for index in 0..4 {
            write_file(&dir.join(format!("f{index}.rs")), "x");
        }
        let ctx = context(&dir, "operation:glob");
        let execution = run_glob(
            json!({"pattern": "*.rs", "root": normalized(&dir), "maxResults": 2}),
            &ctx,
        );
        assert_eq!(execution.outcome, Outcome::Succeeded);
        assert!(execution.truncated);
        let text = output_text(&execution);
        assert_eq!(text.lines().filter(|line| line.contains(".rs")).count(), 2);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn glob_refuses_an_unterminated_character_class() {
        let dir = temp_dir("glob-invalid");
        let ctx = context(&dir, "operation:glob");
        let error = FsGlob
            .prepare(
                &json!({"pattern": "src/[a", "root": normalized(&dir)}),
                &ctx,
            )
            .expect_err("an unterminated class is not a pattern");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(error.message.contains("character class"), "got {error:?}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn glob_refuses_a_root_outside_the_workspace() {
        let dir = temp_dir("glob-fence");
        let outside = temp_dir("glob-fence-outside");
        let ctx = context(&dir, "operation:glob");
        let error = FsGlob
            .prepare(
                &json!({"pattern": "*.rs", "root": normalized(&outside)}),
                &ctx,
            )
            .expect_err("an outside root must be refused");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::remove_dir_all(&outside);
    }

    #[test]
    fn the_glob_matcher_handles_the_shapes_a_model_writes() {
        assert!(glob_match("*.rs", "a.rs"));
        assert!(!glob_match("*.rs", "src/a.rs"), "* stops at a separator");
        assert!(glob_match("**/*.rs", "src/deep/a.rs"));
        assert!(glob_match("a/**/b", "a/b"), "** may match zero directories");
        assert!(glob_match("a/**/b", "a/x/b"));
        assert!(glob_match("f?.txt", "f1.txt"));
        assert!(!glob_match("f?.txt", "f12.txt"));
        assert!(glob_match("f[0-9].txt", "f7.txt"));
        assert!(!glob_match("f[!0-9].txt", "f7.txt"));
        assert!(glob_match("**", "any/thing"));
        assert!(glob_match("**/deep.txt", "src/nested/deep.txt"));
    }

    /// The real noise list of a repository is its own ignore files, not seven directory
    /// names a tool guessed. A generated file a `.gitignore` names is exactly the file a
    /// model must not read as source and then edit.
    #[test]
    fn search_obeys_the_repositorys_own_ignore_files() {
        let dir = temp_dir("search-ignore-files");
        write_file(&dir.join(".gitignore"), "gen/\n*.log\n");
        write_file(&dir.join(".ignore"), "vendor/\n");
        write_file(&dir.join(".rgignore"), "scratch/\n");
        write_file(&dir.join("keep.txt"), "needle kept\n");
        write_file(&dir.join("gen/x.rs"), "needle generated\n");
        write_file(&dir.join("vendor/v.rs"), "needle vendored\n");
        write_file(&dir.join("scratch/s.rs"), "needle scatter\n");
        write_file(&dir.join("noisy.log"), "needle logged\n");
        // An ignore file belongs to its own directory: a nested one is not decoration.
        write_file(&dir.join("nested/.gitignore"), "deeper/\n");
        write_file(&dir.join("nested/keep.rs"), "needle nested kept\n");
        write_file(&dir.join("nested/deeper/gone.rs"), "needle deeper\n");
        let ctx = context(&dir, "operation:search");
        let execution = run_search(
            json!({"pattern": "needle", "root": normalized(&dir)}),
            &ctx,
            CancelToken::new(),
        );
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let text = output_text(&execution);
        assert!(text.contains("keep.txt:1:needle kept"), "got {text:?}");
        assert!(text.contains("nested/keep.rs"), "got {text:?}");
        for skipped in [
            "gen/x.rs",
            "vendor/v.rs",
            "scratch/s.rs",
            "noisy.log",
            "nested/deeper/gone.rs",
        ] {
            assert!(
                !text.contains(skipped),
                "{skipped} is named by an ignore file, so it must not be searched: {text:?}"
            );
        }
        assert!(
            execution.summary.contains("ignore rule"),
            "the answer must say ignore files were honoured instead of implying the tree \
             was only what it walked, got {:?}",
            execution.summary
        );
    }

    #[test]
    fn glob_obeys_the_repositorys_own_ignore_files() {
        let dir = temp_dir("glob-ignore-files");
        write_file(&dir.join(".gitignore"), "gen/\n");
        write_file(&dir.join("keep.rs"), "x");
        write_file(&dir.join("gen/made.rs"), "x");
        let ctx = context(&dir, "operation:glob");
        let execution = run_glob(
            json!({"pattern": "**/*.rs", "root": normalized(&dir)}),
            &ctx,
        );
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let text = output_text(&execution);
        assert!(text.contains("keep.rs"), "got {text:?}");
        assert!(
            !text.contains("gen/made.rs"),
            "the ignore file applies to globbing too: {text:?}"
        );
    }

    /// Version-control metadata and minified bundles are excluded while the tree is being
    /// walked, not removed from a list afterwards: pruning the directory is what makes the
    /// traversal cheap, and a filter after the fact would have already paid for it.
    #[test]
    fn the_walk_prunes_vcs_metadata_and_minified_files() {
        let dir = temp_dir("search-hard-excludes");
        write_file(&dir.join("keep.rs"), "needle kept\n");
        for name in [".svn", ".hg", ".bzr", ".jj", ".sl"] {
            write_file(&dir.join(name).join("store.rs"), "needle in vcs metadata\n");
        }
        write_file(&dir.join("app.min.js"), "needle minified\n");
        let ctx = context(&dir, "operation:search");
        let execution = run_search(
            json!({"pattern": "needle", "root": normalized(&dir)}),
            &ctx,
            CancelToken::new(),
        );
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let text = output_text(&execution);
        assert!(text.contains("keep.rs:1:needle kept"), "got {text:?}");
        for (skipped, label) in [
            (".svn/store.rs", ".svn"),
            (".hg/store.rs", ".hg"),
            (".bzr/store.rs", ".bzr"),
            (".jj/store.rs", ".jj"),
            (".sl/store.rs", ".sl"),
            ("app.min.js", "*.min.js"),
        ] {
            assert!(
                !text.contains(skipped),
                "{label} is excluded at the traversal layer, so {skipped} must not appear: {text:?}"
            );
        }
    }

    /// A file listing that cannot finish in five seconds is asking the wrong question, so
    /// `fs.glob` has one deadline and takes no parameter for it. Refusing the argument is
    /// the honest answer: silently accepting 60 s and returning after 5 s would make the
    /// answer's own report of its deadline a lie.
    #[test]
    fn glob_will_not_take_a_deadline_parameter() {
        let dir = temp_dir("glob-no-deadline-arg");
        write_file(&dir.join("a.rs"), "x");
        let ctx = context(&dir, "operation:glob");
        let error = FsGlob
            .prepare(
                &json!({"pattern": "*.rs", "root": normalized(&dir), "timeoutMs": 60_000}),
                &ctx,
            )
            .expect_err("fs.glob has a fixed deadline and must refuse a parameter for it");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(
            error.message.contains(&GLOB_DEADLINE_MS.to_string()),
            "the refusal must name the deadline it does use, got {:?}",
            error.message
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Three seconds by default, thirty at most. The numbers are the tool's own contract, so
    /// they are derived from the constants rather than written twice.
    #[test]
    fn the_search_deadline_is_three_seconds_by_default_and_thirty_at_most() {
        assert_eq!(
            bounded_timeout(&json!({}), DEFAULT_SEARCH_TIMEOUT_MS),
            DEFAULT_SEARCH_TIMEOUT_MS
        );
        assert_eq!(
            DEFAULT_SEARCH_TIMEOUT_MS, 3_000,
            "the default deadline is part of the tool's contract"
        );
        assert_eq!(
            bounded_timeout(&json!({"timeoutMs": 120_000}), DEFAULT_SEARCH_TIMEOUT_MS),
            MAX_SEARCH_TIMEOUT_MS,
            "an over-large deadline is capped, not honoured"
        );
        assert_eq!(
            bounded_timeout(&json!({"timeoutMs": 1_500}), DEFAULT_SEARCH_TIMEOUT_MS),
            1_500,
            "a deadline inside the range is honoured as asked"
        );
        assert_eq!(
            MAX_SEARCH_TIMEOUT_MS, 30_000,
            "the ceiling is part of the tool's contract"
        );
        assert_eq!(
            FsSearch.descriptor().timeout_ms,
            MAX_SEARCH_TIMEOUT_MS,
            "the descriptor declares the most this tool may hold"
        );
        assert_eq!(
            FsGlob.descriptor().timeout_ms,
            GLOB_DEADLINE_MS,
            "globbing declares its fixed deadline"
        );
    }

    /// A timeout is not "some failure": it is one that names which deadline it hit, so a
    /// caller can tell "the tree is too big for 3 s" from "the command was refused".
    #[test]
    fn a_search_timeout_carries_its_own_reason_code() {
        let dir = temp_dir("search-timeout-code");
        for index in 0..20 {
            write_file(&dir.join(format!("f{index}.txt")), "needle\n");
        }
        let ctx = context(&dir, "operation:search");
        let execution = run_search(
            json!({"pattern": "needle", "root": normalized(&dir), "timeoutMs": 0}),
            &ctx,
            CancelToken::new(),
        );
        assert_eq!(execution.error_class, Some(ErrorClass::Timeout));
        let details = execution
            .details
            .clone()
            .expect("a timeout must say which deadline it hit");
        assert_eq!(
            details.get("reason").and_then(|value| value.as_str()),
            Some(SEARCH_TIMEOUT_REASON),
            "the timeout needs its own reason code, got {details}"
        );
        assert_eq!(
            details.get("deadlineMs").and_then(|value| value.as_u64()),
            Some(0),
            "the deadline the call actually used must be in the answer, got {details}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// One cancel check per *entry*, not per directory: a single directory holding the whole    /// tree is exactly where a per-directory check stops being a deadline at all. The walk
    /// consults the token once for every entry it takes, and this is the seam that makes
    /// that a fact a test holds rather than a claim about timing.
    #[test]
    fn the_walk_consults_the_cancel_token_once_per_entry() {
        let dir = temp_dir("walk-per-entry-cancel");
        for index in 0..40 {
            write_file(&dir.join(format!("f{index:02}.txt")), "needle\n");
        }
        let cancel = CancelToken::new();
        let seen = std::rc::Rc::new(std::cell::Cell::new(0usize));
        let watcher = seen.clone();
        let token = cancel.clone();
        crate::walk::on_entry(move |index| {
            watcher.set(index);
            if index == 5 {
                token.cancel("test", "turn");
            }
        });
        let walk = crate::walk::files(
            &dir,
            Some(Instant::now() + Duration::from_secs(30)),
            &cancel,
            1_000,
        );
        crate::walk::on_entry(|_| {});
        assert!(
            walk.cancelled,
            "the walk must observe a cancel that arrives after it started"
        );
        assert!(
            seen.get() <= 5,
            "the check must be per entry: it fired at entry {} ",
            seen.get()
        );
        assert!(
            walk.files.len() <= 6,
            "nothing may be collected past the entry that saw the cancel, got {} file(s)",
            walk.files.len()
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The tier that puts the whole machine in reach is a *permission* answer, and a walk of
    /// a drive root is not a bigger permission — it is a worse question, whose answer is "the
    /// first 5 000 files of a disk" presented as "the matches".
    #[test]
    fn a_search_cannot_start_at_a_filesystem_root() {
        let dir = temp_dir("search-open-drive-root");
        write_file(&dir.join("a.txt"), "needle\n");
        let ctx = open_context(&dir, "operation:search");
        let started = Instant::now();
        for target in ["C:/", "D:/"] {
            if !Path::new(target).is_dir() {
                continue;
            }
            let error = FsSearch
                .prepare(&json!({"pattern": "needle", "root": target}), &ctx)
                .expect_err("a filesystem root is not a search target");
            assert_eq!(error.class, ErrorClass::InvalidInput);
            assert!(
                error.message.contains("filesystem root"),
                "the refusal must say what it refused, got {:?}",
                error.message
            );
        }
        let error = FsGlob
            .prepare(&json!({"pattern": "**/*.rs", "root": "C:/"}), &ctx)
            .expect_err("globbing a drive root is the same mistake");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(
            started.elapsed() < Duration::from_millis(100),
            "the refusal must not walk first; it took {:?}",
            started.elapsed()
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Home holds every browser profile and every secret on the machine. A search is not the
    /// way to look at it, in any tier.
    #[test]
    fn a_search_cannot_start_at_the_users_home_directory() {
        let dir = temp_dir("search-open-home");
        write_file(&dir.join("a.txt"), "needle\n");
        let ctx = open_context(&dir, "operation:search");
        let home = std::env::var("USERPROFILE")
            .or_else(|_| std::env::var("HOME"))
            .expect("a home directory to refuse");
        let home = home.replace('\\', "/");
        for target in [home.clone(), format!("{home}/")] {
            let error = FsSearch
                .prepare(&json!({"pattern": "needle", "root": target}), &ctx)
                .expect_err("the user's home is not a search target");
            assert_eq!(error.class, ErrorClass::InvalidInput);
            assert!(
                error.message.contains("home directory"),
                "the refusal must say what it refused, got {:?}",
                error.message
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// The walker already refuses to enter a dependency or build tree, so a search *inside*
    /// one would answer "no matches" over a tree nobody looked at. Refusing the target is the
    /// honest version of the same rule.
    #[test]
    fn a_search_refuses_a_tree_its_own_walker_excludes() {
        let dir = temp_dir("search-excluded-target");
        write_file(&dir.join("node_modules/pkg/index.js"), "needle vendored\n");
        write_file(&dir.join("keep.txt"), "needle kept\n");
        let ctx = context(&dir, "operation:search");
        let error = FsSearch
            .prepare(
                &json!({"pattern": "needle", "root": normalized(&dir.join("node_modules"))}),
                &ctx,
            )
            .expect_err("a tree the walker never enters is not a search target");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        assert!(
            error.message.contains("node_modules"),
            "the refusal must name the tree, got {:?}",
            error.message
        );
        // And the same tree named from outside the workspace, in the open tier.
        let open = open_context(&dir, "operation:search");
        let error = FsGlob
            .prepare(
                &json!({
                    "pattern": "**/*.js",
                    "root": normalized(&dir.join("node_modules"))
                }),
                &open,
            )
            .expect_err("the open tier does not make an excluded tree searchable");
        assert_eq!(error.class, ErrorClass::InvalidInput);
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A truncation that only says "more may exist" leaves the model repeating the same call.
    /// Each of the four ways an answer can stop early must name the **parameter** that would
    /// show the rest, so the next call is different from this one.
    #[test]
    fn every_truncation_names_the_parameter_that_shows_the_rest() {
        fn says_what_to_change(text: &str, what: &str) {
            assert!(
                text.contains("narrow") || text.contains("raise"),
                "{what}: the truncation must tell the caller what to change, got {text:?}"
            );
            let names = ["maxResults", "root", "pattern", "glob"];
            assert!(
                names.iter().any(|name| text.contains(name)),
                "{what}: it must name an adjustable parameter out of {names:?}, got {text:?}"
            );
        }

        let capped = search_execution(
            Scan {
                capped: true,
                matches: 200,
                ..Scan::default()
            },
            "C:/ws",
            200,
            3_000,
            32 * 1024,
        );
        says_what_to_change(&capped.summary, "search maxResults");
        says_what_to_change(&output_text(&capped), "search maxResults (output)");
        assert!(
            capped.summary.contains(&MAX_RESULTS_CAP.to_string()),
            "the ceiling of maxResults is part of the advice: {:?}",
            capped.summary
        );

        let walked = search_execution(
            Scan {
                walk_truncated: true,
                ..Scan::default()
            },
            "C:/ws",
            200,
            3_000,
            32 * 1024,
        );
        says_what_to_change(&walked.summary, "search walk limit");
        says_what_to_change(&output_text(&walked), "search walk limit (output)");

        let budgeted = search_execution(
            Scan {
                budget_exhausted: true,
                matches: 5,
                ..Scan::default()
            },
            "C:/ws",
            200,
            3_000,
            32 * 1024,
        );
        says_what_to_change(&budgeted.summary, "search byte budget");
        says_what_to_change(&output_text(&budgeted), "search byte budget (output)");

        let glob_capped = glob_execution(
            Scan {
                capped: true,
                matches: 2,
                ..Scan::default()
            },
            "C:/ws",
            200,
            32 * 1024,
            GLOB_DEADLINE_MS,
        );
        says_what_to_change(&glob_capped.summary, "glob maxResults");
    }

    /// The user-visible half of the walk's boundary: a workspace under a directory whose
    /// `.gitignore` says `*.log` still searches and globs its own log files, while the
    /// workspace's own ignore file keeps working.
    #[test]
    fn search_and_glob_see_a_log_the_workspace_parent_ignores() {
        let parent = temp_dir("search-parent-ignore");
        write_file(&parent.join(".gitignore"), "*.log\n");
        let dir = parent.join("workspace");
        let mut large = String::new();
        for number in 1..=1499 {
            large.push_str(&format!("line {number}\n"));
        }
        large.push_str("1500 异常：RARE-FERN-613\n");
        write_file(&dir.join("notes/large.log"), &large);
        write_file(
            &dir.join("notes/extra.txt"),
            "RARE-FERN-613 appears here too\n",
        );
        write_file(&dir.join(".gitignore"), "private.txt\n");
        write_file(&dir.join("private.txt"), "RARE-FERN-613 must stay hidden\n");

        let ctx = context(&dir, "operation:search-parent-ignore");
        let execution = run_search(
            json!({"pattern": "RARE-FERN-613", "root": normalized(&dir)}),
            &ctx,
            CancelToken::new(),
        );
        assert_eq!(
            execution.outcome,
            Outcome::Succeeded,
            "{}",
            execution.summary
        );
        let text = output_text(&execution);
        assert!(
            text.contains("notes/large.log:1500:"),
            "the log is searched: {text:?}"
        );
        assert!(
            text.contains("notes/extra.txt:1:"),
            "the other file is searched: {text:?}"
        );
        assert!(
            !text.contains("private.txt"),
            "the workspace's own ignore file still applies: {text:?}"
        );

        let glob = run_glob(json!({"pattern": "**/*", "root": normalized(&dir)}), &ctx);
        assert_eq!(glob.outcome, Outcome::Succeeded, "{}", glob.summary);
        let listing = output_text(&glob);
        assert!(
            listing.contains("notes/large.log"),
            "the log is listed: {listing:?}"
        );
        assert!(
            !listing.contains("private.txt"),
            "the workspace's own ignore file still applies: {listing:?}"
        );
        let _ = std::fs::remove_dir_all(&parent);
    }
}
