//! Workspace-change evidence for review invalidation and tracked path fingerprints.

use super::fish_review::{BaselineState, HostExecObservation, PathBaseline, ReviewState};
use pet_kernel::artifacts::WorkspaceChanges;
use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::TargetKind;
use pet_kernel::ports::{PreparedCall, ToolDescriptor, ToolExecution, REWIND_COMMITS_KEY};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::io::Read;
use std::path::Path;

#[cfg(test)]
pub(crate) mod normalize_probe {
    use std::cell::Cell;

    thread_local! {
        static CALLS: Cell<usize> = const { Cell::new(0) };
    }

    pub(crate) fn record() {
        CALLS.with(|calls| calls.set(calls.get().saturating_add(1)));
    }

    pub(crate) fn reset() {
        CALLS.with(|calls| calls.set(0));
    }

    pub(crate) fn count() -> usize {
        CALLS.with(Cell::get)
    }
}

fn normalize_display_path(path: &str) -> String {
    #[cfg(test)]
    normalize_probe::record();
    pet_kernel::paths::display_path(Path::new(path))
}

fn normalize_display_path_buf(path: &Path) -> String {
    #[cfg(test)]
    normalize_probe::record();
    pet_kernel::paths::display_path(path)
}

/// Identity of an already resolved display path for containment and deduplication.
/// Performs no filesystem access: paths are canonicalized once at their resolution seam.
pub fn path_identity(path: &str) -> String {
    let text = pet_kernel::paths::strip_verbatim(path);
    let trimmed = text.trim_end_matches('/');
    if cfg!(windows) {
        trimmed.to_lowercase()
    } else {
        trimmed.to_string()
    }
}

/// One canonical workspace root, resolved once so repeated path checks share its identity.
pub(super) struct WorkspaceRoot {
    display: String,
    key: String,
}

impl WorkspaceRoot {
    pub(super) fn new(root: &str) -> Self {
        let display = normalize_display_path(root);
        let key = path_identity(&display);
        Self { display, key }
    }

    pub(super) fn display(&self) -> &str {
        &self.display
    }

    pub(super) fn contains_display(&self, path: &str) -> bool {
        inside_root(&path_identity(path), &self.key)
    }

    /// Resolves a raw (possibly relative or link-bearing) path against this workspace and
    /// keeps it only when the resolved file stays inside the fence.
    pub(super) fn resolve(&self, path: &str) -> Option<String> {
        let candidate = Path::new(path);
        let joined = if candidate.is_absolute() {
            candidate.to_path_buf()
        } else {
            Path::new(&self.display).join(candidate)
        };
        let display = normalize_display_path_buf(&joined);
        self.contains_display(&display).then_some(display)
    }

    /// A path produced by the broad scan: already canonical and display-formatted, so its
    /// containment check is lexical and needs no second canonicalization.
    pub(super) fn scan_display(&self, path: &str) -> Option<String> {
        let display = pet_kernel::paths::strip_verbatim(path);
        if self.contains_display(&display) {
            return Some(display);
        }
        if Path::new(path).is_absolute() {
            None
        } else {
            self.resolve(path)
        }
    }

    /// Resolves a tool/merge-provided path; returns its display identity and whether it
    /// stays inside the workspace.
    pub(super) fn normalize_change_path(&self, path: &str) -> (String, bool) {
        match self.resolve(path) {
            Some(display) => (display, true),
            None => (pet_kernel::paths::strip_verbatim(path), false),
        }
    }

    /// Resolves a scan-produced changed path without canonicalizing it a second time.
    pub(super) fn normalize_scan_change_path(&self, path: &str) -> (String, bool) {
        match self.scan_display(path) {
            Some(display) => (display, true),
            None => (pet_kernel::paths::strip_verbatim(path), false),
        }
    }
}

/// What a settled execution established about the workspace.
///
/// Three outcomes, kept distinct because only one of them may leave a previous review
/// standing: a failed, cut-short or refused scan that lists no files is not evidence
/// that the workspace stayed still.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum WorkspaceChange {
    /// The execution demonstrably changed the workspace: committed merge paths, files the
    /// scan saw changed, or a direct target whose bytes differ.
    Observed,
    /// The evidence covers the whole workspace (or the direct target) and shows no change.
    ProvenUnchanged,
    /// The execution may have changed the workspace, but its evidence does not cover
    /// enough of it to prove either way; the previous review cannot be kept.
    InsufficientCoverage,
}

/// Whether a committed merge directly states workspace paths it wrote or deleted.
fn committed_workspace_writes(execution: &ToolExecution) -> bool {
    let Some(details) = execution.details.as_ref() else {
        return false;
    };
    ["written", "deleted"].iter().any(|key| {
        details
            .get(*key)
            .and_then(Value::as_array)
            .is_some_and(|paths| !paths.is_empty())
    })
}

/// One tracked path's bytes at a point in time.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum PathFingerprint {
    Missing,
    Digest(String),
    Unreadable,
}

/// What the targeted before/after comparison of tracked workspace paths established.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum TrackedWorkspaceChange {
    Changed,
    Unchanged,
    Uncertain,
}

/// Bounded first-version prefix kept for each captured path. The digest still covers the
/// whole file, so a large file is bounded in memory/evidence while remaining verifiable.
pub(super) const PRE_IMAGE_MAX_BYTES: usize = 64 * 1024;

/// Upper bound on characters of one `exec.run` output kept as the reviewer preview.
const EXEC_OBSERVATION_PREVIEW_CHARS: usize = 1_200;

/// Whether two paths name the same file identity (used by tests and callers that hold
/// only resolved or consistently relative display paths).
#[cfg(test)]
pub(super) fn same_workspace_path(first: &str, second: &str) -> bool {
    path_identity(first) == path_identity(second)
}

/// The direct file path a write-effect call is about to mutate, when it names one inside
/// the workspace. Commands have no attributable target path; their workspace changes are
/// reported by the scan instead.
pub(super) fn prepared_write_target(
    workspace_root: &str,
    prepared: &PreparedCall,
    descriptor: &ToolDescriptor,
) -> Option<String> {
    if descriptor.effect_class != pet_kernel::event::EffectClass::Write {
        return None;
    }
    let raw = prepared
        .observation
        .as_ref()
        .filter(|observation| {
            observation.target_kind == TargetKind::File && !observation.normalized.is_empty()
        })
        .map(|observation| observation.normalized.as_str())
        .or_else(|| prepared.arguments.get("path").and_then(Value::as_str))
        .filter(|path| !path.is_empty())?;
    workspace_path_inside(workspace_root, raw)
}

fn hex(bytes: &[u8]) -> String {
    use std::fmt::Write as _;
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        let _ = write!(&mut out, "{byte:02x}");
    }
    out
}

/// Reads a path's first-version bytes before a write: the whole-file digest is computed
/// streaming while only a bounded prefix is retained. Missing is distinct from unreadable.
pub(super) fn capture_path_baseline(path: &str) -> PathBaseline {
    let unreadable = |in_place: bool| PathBaseline {
        path: path.to_string(),
        state: BaselineState::Unreadable,
        digest: None,
        bytes: 0,
        content: Vec::new(),
        truncated: false,
        in_place,
    };
    match std::fs::File::open(path) {
        Ok(mut file) => {
            if file.metadata().map(|meta| meta.is_dir()).unwrap_or(false) {
                return unreadable(true);
            }
            let mut hasher = Sha256::new();
            let mut content = Vec::new();
            let mut total: u64 = 0;
            let mut truncated = false;
            let mut chunk = [0u8; 8 * 1024];
            loop {
                match file.read(&mut chunk) {
                    Ok(0) => break,
                    Ok(read) => {
                        total = total.saturating_add(read as u64);
                        hasher.update(&chunk[..read]);
                        let remaining = PRE_IMAGE_MAX_BYTES.saturating_sub(content.len());
                        if remaining > 0 {
                            let take = remaining.min(read);
                            content.extend_from_slice(&chunk[..take]);
                            if take < read {
                                truncated = true;
                            }
                        } else {
                            truncated = true;
                        }
                    }
                    Err(_) => return unreadable(true),
                }
            }
            PathBaseline {
                path: path.to_string(),
                state: BaselineState::Captured,
                digest: Some(format!(
                    "{}{}",
                    pet_kernel::canonical::DIGEST_PREFIX,
                    hex(hasher.finalize().as_slice())
                )),
                bytes: total,
                content,
                truncated,
                in_place: true,
            }
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => PathBaseline {
            path: path.to_string(),
            state: BaselineState::Missing,
            digest: None,
            bytes: 0,
            content: Vec::new(),
            truncated: false,
            in_place: false,
        },
        Err(_) => unreadable(std::fs::symlink_metadata(path).is_ok()),
    }
}

fn outcome_name(outcome: pet_kernel::event::Outcome) -> &'static str {
    match outcome {
        pet_kernel::event::Outcome::Succeeded => "succeeded",
        pet_kernel::event::Outcome::Failed => "failed",
        pet_kernel::event::Outcome::CancelledQuiescent => "cancelled",
        pet_kernel::event::Outcome::OutcomeUnknown => "outcome_unknown",
        pet_kernel::event::Outcome::NotStarted => "not_started",
    }
}

fn exec_output_preview(execution: &ToolExecution) -> String {
    let Some(bytes) = execution.output.as_ref() else {
        return String::new();
    };
    let text = match serde_json::from_slice::<Value>(bytes) {
        Ok(value) => {
            let stdout = value
                .get("stdoutText")
                .and_then(Value::as_str)
                .unwrap_or_default();
            let stderr = value
                .get("stderrText")
                .and_then(Value::as_str)
                .unwrap_or_default();
            if !stdout.is_empty() || !stderr.is_empty() {
                if stderr.is_empty() {
                    stdout.to_string()
                } else if stdout.is_empty() {
                    stderr.to_string()
                } else {
                    format!("{stdout}\n[stderr]\n{stderr}")
                }
            } else {
                let head = value
                    .pointer("/preview/head")
                    .and_then(Value::as_str)
                    .unwrap_or_default();
                let tail = value
                    .pointer("/preview/tail")
                    .and_then(Value::as_str)
                    .unwrap_or_default();
                if head.is_empty() && tail.is_empty() {
                    value.to_string()
                } else if tail.is_empty() {
                    head.to_string()
                } else {
                    format!("{head}\n...\n{tail}")
                }
            }
        }
        Err(_) => String::from_utf8_lossy(bytes).into_owned(),
    };
    crate::bounded(&text, EXEC_OBSERVATION_PREVIEW_CHARS)
}

/// One `exec.run` execution's raw host facts. Only commands that actually started are
/// recorded; a refused or never-started call did not execute.
pub(super) fn exec_host_observation(
    prepared: &PreparedCall,
    execution: &ToolExecution,
    workspace_root: &str,
    verification_candidate: bool,
) -> Option<HostExecObservation> {
    if prepared.tool_name != "exec.run" || !execution.side_effect_started {
        return None;
    }
    let program = prepared
        .exec
        .as_ref()
        .and_then(|exec| exec.resolved_executable.clone())
        .filter(|program| !program.trim().is_empty())
        .or_else(|| {
            prepared
                .arguments
                .get("program")
                .and_then(Value::as_str)
                .map(str::to_string)
        })?;
    let mut argv = vec![program];
    if let Some(args) = prepared.arguments.get("args").and_then(Value::as_array) {
        for arg in args {
            if let Some(text) = arg.as_str() {
                argv.push(text.to_string());
            }
        }
    }
    let cwd = prepared
        .exec
        .as_ref()
        .and_then(|exec| exec.cwd.clone())
        .filter(|cwd| !cwd.trim().is_empty())
        .or_else(|| {
            prepared
                .arguments
                .get("cwd")
                .and_then(Value::as_str)
                .filter(|cwd| !cwd.trim().is_empty())
                .map(str::to_string)
        })
        .unwrap_or_else(|| pet_kernel::paths::display_path(std::path::Path::new(workspace_root)));
    Some(HostExecObservation {
        operation_id: prepared.operation_id.clone(),
        argv,
        cwd: Some(cwd),
        exit_code: execution.exit_code,
        outcome: outcome_name(execution.outcome).to_string(),
        output_digest: execution.output_digest.clone(),
        output_preview: exec_output_preview(execution),
        verification_candidate,
        recorded_at: pet_kernel::time::now_rfc3339_millis(),
    })
}

#[cfg(test)]
pub(crate) mod test_probe {
    use std::sync::Mutex;

    static READS: Mutex<Vec<String>> = Mutex::new(Vec::new());

    pub(crate) fn record(path: &str) {
        if let Ok(mut reads) = READS.lock() {
            reads.push(path.to_string());
        }
    }

    pub(crate) fn snapshot() -> Vec<String> {
        READS.lock().map(|reads| reads.clone()).unwrap_or_default()
    }
}

fn fingerprint_workspace_path(path: &str) -> PathFingerprint {
    #[cfg(test)]
    test_probe::record(path);
    match std::fs::read(path) {
        Ok(bytes) => PathFingerprint::Digest(sha256_digest(&bytes)),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => PathFingerprint::Missing,
        Err(_) => PathFingerprint::Unreadable,
    }
}

/// Resolves a tracked or prepared path against the workspace and keeps it only when it
/// stays inside the fence.
pub(super) fn workspace_path_inside(root: &str, path: &str) -> Option<String> {
    WorkspaceRoot::new(root).resolve(path)
}

fn tracked_workspace_change(before: &[(String, PathFingerprint)]) -> TrackedWorkspaceChange {
    let mut uncertain = false;
    for (path, prior) in before {
        let now = fingerprint_workspace_path(path);
        if *prior == now {
            if matches!(prior, PathFingerprint::Unreadable) {
                uncertain = true;
            }
            continue;
        }
        if matches!(prior, PathFingerprint::Unreadable)
            || matches!(now, PathFingerprint::Unreadable)
        {
            uncertain = true;
        } else {
            return TrackedWorkspaceChange::Changed;
        }
    }
    if uncertain {
        TrackedWorkspaceChange::Uncertain
    } else {
        TrackedWorkspaceChange::Unchanged
    }
}

fn baseline_without_original(
    path: String,
    digest: Option<String>,
    bytes: u64,
    in_place: bool,
) -> PathBaseline {
    PathBaseline {
        path,
        state: BaselineState::Unavailable,
        digest,
        bytes,
        content: Vec::new(),
        truncated: false,
        in_place,
    }
}

struct BaselineBindings {
    bindings: Vec<PathBaseline>,
    index: HashMap<String, usize>,
}

impl BaselineBindings {
    fn new() -> Self {
        Self {
            bindings: Vec::new(),
            index: HashMap::new(),
        }
    }

    fn contains_key(&self, key: &str) -> bool {
        self.index.contains_key(key)
    }

    fn push_first(&mut self, key: String, binding: PathBaseline) {
        if self.index.contains_key(&key) {
            return;
        }
        self.index.insert(key, self.bindings.len());
        self.bindings.push(binding);
    }

    fn into_vec(self) -> Vec<PathBaseline> {
        self.bindings
    }
}

fn missing_baseline(path: String) -> PathBaseline {
    PathBaseline {
        path,
        state: BaselineState::Missing,
        digest: None,
        bytes: 0,
        content: Vec::new(),
        truncated: false,
        in_place: false,
    }
}

/// What one execution's scan evidence says about paths the broad scan covers.
pub(super) struct ExecutionScanCoverage {
    /// The scan block was present and both scans were complete, refusal-free and not truncated.
    pub complete: bool,
    pub truncated: bool,
    pub has_scan: bool,
    /// Identity keys of entries either scan refused (a file or a directory prefix).
    pub refused_paths: Vec<String>,
}

/// Summarises an execution's scan block for path-specific capture uncertainty.
pub(super) fn execution_scan_coverage(execution: &ToolExecution) -> ExecutionScanCoverage {
    match execution
        .details
        .as_ref()
        .and_then(WorkspaceChanges::from_details)
    {
        Some(changes) => {
            let truncated = changes.before.truncated || changes.after.truncated;
            let refused_paths = changes
                .refused
                .iter()
                .map(|entry| path_identity(&entry.path))
                .collect();
            ExecutionScanCoverage {
                complete: changes.complete && changes.refused.is_empty() && !truncated,
                truncated,
                has_scan: true,
                refused_paths,
            }
        }
        None => ExecutionScanCoverage {
            complete: false,
            truncated: false,
            has_scan: false,
            refused_paths: Vec::new(),
        },
    }
}

/// First-known-change bindings an execution established from its own committed facts:
/// scan differences (`added`/`modified`/`removed`) and merge `written`/`deleted` paths.
/// The scan's previous digest is retained as metadata when known, while the command's
/// result bytes are never read as the original content. Modified/removed old digests are
/// recorded before `added`, so a same-identity rename keeps the old digest. An incomplete
/// scan's `added` path is unavailable with existence unknown (never the new-file shape).
pub(super) fn execution_baseline_bindings(
    workspace_root: &str,
    execution: &ToolExecution,
) -> Vec<PathBaseline> {
    let root = WorkspaceRoot::new(workspace_root);
    let mut bindings = BaselineBindings::new();
    let details = execution.details.as_ref();
    let changes = details.and_then(WorkspaceChanges::from_details);
    if let Some(changes) = &changes {
        for modified in &changes.modified {
            let Some(path) = root.scan_display(&modified.path) else {
                continue;
            };
            let key = path_identity(&path);
            bindings.push_first(
                key,
                baseline_without_original(
                    path,
                    modified.previous_sha256.clone(),
                    modified.previous_bytes.unwrap_or(0),
                    true,
                ),
            );
        }
        for removed in &changes.removed {
            let Some(path) = root.scan_display(&removed.path) else {
                continue;
            };
            let key = path_identity(&path);
            bindings.push_first(
                key,
                baseline_without_original(path, Some(removed.sha256.clone()), removed.bytes, true),
            );
        }
        for added in &changes.added {
            let Some(path) = root.scan_display(&added.path) else {
                continue;
            };
            let key = path_identity(&path);
            if changes.complete {
                bindings.push_first(key, missing_baseline(path));
            } else {
                bindings.push_first(key, baseline_without_original(path, None, 0, true));
            }
        }
    }
    if let Some(details) = details {
        let added_keys: HashSet<String> = changes
            .as_ref()
            .map(|changes| {
                changes
                    .added
                    .iter()
                    .filter_map(|added| root.scan_display(&added.path))
                    .map(|path| path_identity(&path))
                    .collect()
            })
            .unwrap_or_default();
        let removed_by_key: HashMap<String, &pet_kernel::artifacts::WorkspaceFileFingerprint> =
            changes
                .as_ref()
                .map(|changes| {
                    changes
                        .removed
                        .iter()
                        .filter_map(|removed| {
                            root.scan_display(&removed.path)
                                .map(|path| (path_identity(&path), removed))
                        })
                        .collect()
                })
                .unwrap_or_default();
        for key in ["written", "deleted"] {
            let Some(items) = details.get(key).and_then(Value::as_array) else {
                continue;
            };
            for item in items {
                let Some(raw) = item.as_str() else {
                    continue;
                };
                let Some(path) = root.resolve(raw) else {
                    continue;
                };
                let identity = path_identity(&path);
                if bindings.contains_key(&identity) {
                    continue;
                }
                if key == "deleted" {
                    let removed = removed_by_key.get(&identity).copied();
                    bindings.push_first(
                        identity,
                        baseline_without_original(
                            path,
                            removed.map(|removed| removed.sha256.clone()),
                            removed.map_or(0, |removed| removed.bytes),
                            true,
                        ),
                    );
                } else {
                    let known_complete = changes.as_ref().is_some_and(|changes| changes.complete);
                    if known_complete && added_keys.contains(&identity) {
                        bindings.push_first(identity, missing_baseline(path));
                    } else {
                        // Complete scans prove an existing non-added path existed before;
                        // without a complete scan existence stays unknown and never claims
                        // a brand-new file (inPlace:false, bytes:0).
                        bindings
                            .push_first(identity, baseline_without_original(path, None, 0, true));
                    }
                }
            }
        }
    }
    bindings.into_vec()
}

/// Tracked paths whose point fingerprint moved during an execution. Only the prior
/// fingerprint (old digest, absence, or unreadable) is known, so the binding states the
/// original is unavailable rather than filling it from current bytes.
pub(super) fn tracked_baseline_bindings(
    workspace_root: &str,
    before: &[(String, PathFingerprint)],
) -> Vec<PathBaseline> {
    let root = WorkspaceRoot::new(workspace_root);
    let mut bindings: Vec<PathBaseline> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    for (path, prior) in before {
        let now = fingerprint_workspace_path(path);
        if *prior == now {
            continue;
        }
        let Some(resolved) = root.resolve(path) else {
            continue;
        };
        if !seen.insert(path_identity(&resolved)) {
            continue;
        }
        let binding = match prior {
            PathFingerprint::Missing => missing_baseline(resolved),
            PathFingerprint::Digest(digest) => {
                baseline_without_original(resolved, Some(digest.clone()), 0, true)
            }
            PathFingerprint::Unreadable => baseline_without_original(resolved, None, 0, true),
        };
        bindings.push(binding);
    }
    bindings
}

pub(super) fn push_identity_path(
    paths: &mut Vec<(String, bool)>,
    index: &mut HashMap<String, usize>,
    path: String,
    inside: bool,
) {
    let key = path_identity(&path);
    match index.get(&key) {
        Some(&at) => {
            if inside {
                paths[at].1 = true;
            }
        }
        None => {
            index.insert(key, paths.len());
            paths.push((path, inside));
        }
    }
}

/// Every workspace path an execution committed or reported as changed: the normalized
/// direct target, rewind commits, scan differences, and committed merge facts. Merge
/// relative paths are resolved to the workspace-absolute identity, and duplicates share
/// one entry. The boolean marks whether the identity stays inside the workspace. These
/// become tracked candidate paths for later point fingerprints.
pub(super) fn execution_committed_paths(
    workspace_root: &str,
    prepared: &PreparedCall,
    descriptor: &ToolDescriptor,
    execution: &ToolExecution,
) -> Vec<(String, bool)> {
    let root = WorkspaceRoot::new(workspace_root);
    let mut paths: Vec<(String, bool)> = Vec::new();
    let mut index: HashMap<String, usize> = HashMap::new();
    if descriptor.effect_class.can_change_workspace() {
        if let Some(observation) = prepared.observation.as_ref() {
            if observation.target_kind == TargetKind::File && !observation.normalized.is_empty() {
                let (display, inside) = root.normalize_change_path(&observation.normalized);
                push_identity_path(&mut paths, &mut index, display, inside);
            }
        } else if prepared.tool_name.starts_with("fs.") {
            if let Some(path) = prepared.arguments["path"].as_str() {
                let (display, inside) = root.normalize_change_path(path);
                push_identity_path(&mut paths, &mut index, display, inside);
            }
        }
    }
    let Some(details) = execution.details.as_ref() else {
        return paths;
    };
    if let Some(commits) = details.get(REWIND_COMMITS_KEY).and_then(Value::as_array) {
        for commit in commits {
            if let Some(path) = commit.get("path").and_then(Value::as_str) {
                let (display, inside) = root.normalize_change_path(path);
                push_identity_path(&mut paths, &mut index, display, inside);
            }
        }
    }
    if let Some(changes) = WorkspaceChanges::from_details(details) {
        for (path, _digest) in changes.touched() {
            let (display, inside) = root.normalize_scan_change_path(path);
            push_identity_path(&mut paths, &mut index, display, inside);
        }
        for removed in &changes.removed {
            let (display, inside) = root.normalize_scan_change_path(&removed.path);
            push_identity_path(&mut paths, &mut index, display, inside);
        }
    }
    for key in ["written", "deleted"] {
        if let Some(items) = details.get(key).and_then(Value::as_array) {
            for item in items {
                if let Some(path) = item.as_str() {
                    let (display, inside) = root.normalize_change_path(path);
                    push_identity_path(&mut paths, &mut index, display, inside);
                }
            }
        }
    }
    paths
}

/// Whether this settled execution actually changed the workspace, rather than merely
/// being a tool that is *allowed* to. `exec.run node --version` is not a change; a
/// verifying command must not be read as "the deliverable moved after the review".
pub(super) fn workspace_change(
    prepared: &PreparedCall,
    descriptor: &ToolDescriptor,
    execution: &ToolExecution,
    tracked_before: &[(String, PathFingerprint)],
    tracked_overflow: bool,
) -> WorkspaceChange {
    // Positive facts the execution reported directly take precedence over any scan: a
    // merge that committed `written`/`deleted` paths changed the workspace even if the
    // scan was cut short before reaching them, and `task.merge` only begins its side
    // effect when it is about to touch files.
    if committed_workspace_writes(execution)
        || (descriptor.name == "task.merge" && execution.side_effect_started)
    {
        return WorkspaceChange::Observed;
    }
    let tracked = tracked_workspace_change(tracked_before);
    if tracked == TrackedWorkspaceChange::Changed {
        return WorkspaceChange::Observed;
    }
    if let Some(changes) = execution
        .details
        .as_ref()
        .and_then(WorkspaceChanges::from_details)
    {
        if changes.changed() > 0 || !changes.removed.is_empty() {
            return WorkspaceChange::Observed;
        }
        if changes.complete && changes.refused.is_empty() {
            // A complete scan with no change is a proof that the workspace stood still,
            // including for a verifying command that was allowed to write but did not.
            // Tracked deliverable paths are fingerprinted separately, so a skipped tree
            // directory does not turn this proof into a review on every verification.
            return if execution.side_effect_started
                && (tracked == TrackedWorkspaceChange::Uncertain || tracked_overflow)
            {
                WorkspaceChange::InsufficientCoverage
            } else {
                WorkspaceChange::ProvenUnchanged
            };
        }
        return if execution.side_effect_started {
            WorkspaceChange::InsufficientCoverage
        } else {
            WorkspaceChange::ProvenUnchanged
        };
    }
    match descriptor.name.as_str() {
        "fs.write" | "fs.edit" | "doc.replace" => {
            let before = prepared
                .observation
                .as_ref()
                .and_then(|observation| observation.version.clone());
            let path = prepared
                .observation
                .as_ref()
                .map(|observation| observation.normalized.as_str())
                .or_else(|| prepared.arguments["path"].as_str());
            let after = path
                .and_then(|path| std::fs::read(path).ok())
                .map(|bytes| pet_kernel::canonical::sha256_digest(&bytes));
            match (before, after) {
                (Some(before), Some(after)) if before == after => WorkspaceChange::ProvenUnchanged,
                (None, None) => WorkspaceChange::ProvenUnchanged,
                _ => WorkspaceChange::Observed,
            }
        }
        "exec.run" | "exec.start" | "task.merge" => {
            if !execution.side_effect_started {
                WorkspaceChange::ProvenUnchanged
            } else {
                WorkspaceChange::InsufficientCoverage
            }
        }
        _ => WorkspaceChange::ProvenUnchanged,
    }
}

/// Feeds one settlement's workspace evidence into the review candidate. Only an observed
/// change or insufficient coverage invalidates the reviewed candidate; a complete scan
/// proving no change leaves it standing.
pub(super) fn apply_workspace_evidence(
    review: &mut ReviewState,
    prepared: &PreparedCall,
    change: WorkspaceChange,
) -> bool {
    match change {
        WorkspaceChange::ProvenUnchanged => false,
        WorkspaceChange::Observed => {
            review.record(prepared);
            true
        }
        WorkspaceChange::InsufficientCoverage => {
            // Coverage is incomplete (or a command had no scan): the review candidate is
            // invalidated, but no real file change was observed, so freshness stays honest.
            review.record_insufficient_coverage(prepared);
            true
        }
    }
}

/// The resolved path of `path` when it lands inside `root`, and `None` when it does not.
///
/// The tool that produced the path already resolved it, but this is the decision about
/// what a verification may stand on, so it is made here too: a lexical comparison would
/// accept a junction that points elsewhere, and the candidate is therefore resolved
/// (which follows links and junctions) before the two are compared. Windows paths are
/// compared case-insensitively because the file system is.
pub(super) fn adoptable_path(root: &str, path: &str) -> Option<String> {
    let candidate = Path::new(path);
    if !candidate.is_absolute() {
        return None;
    }
    let workspace = WorkspaceRoot::new(root);
    let resolved = normalize_display_path_buf(candidate);
    workspace.contains_display(&resolved).then_some(resolved)
}

fn inside_root(candidate_key: &str, root_key: &str) -> bool {
    candidate_key == root_key
        || candidate_key
            .strip_prefix(root_key.trim_end_matches('/'))
            .map(|rest| rest.starts_with('/'))
            .unwrap_or(false)
}

/// Fingerprints the review-tracked workspace paths taken after every gate and immediately
/// before a call's side effect, so a skipped scan directory cannot hide a changed deliverable.
pub(super) fn review_workspace_baseline<'a>(
    root: &str,
    tracked_paths: impl IntoIterator<Item = &'a str>,
) -> Vec<(String, PathFingerprint)> {
    let workspace = WorkspaceRoot::new(root);
    let mut baseline: Vec<(String, PathFingerprint)> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    for known in tracked_paths {
        let Some(path) = workspace.resolve(known) else {
            continue;
        };
        if !seen.insert(path_identity(&path)) {
            continue;
        }
        let fingerprint = fingerprint_workspace_path(&path);
        baseline.push((path, fingerprint));
    }
    baseline
}

#[cfg(test)]
mod workspace_candidate_tests {
    use super::{apply_workspace_evidence, workspace_change, WorkspaceChange};
    use pet_kernel::artifacts::{
        WorkspaceChanges, WorkspaceFileChange, WorkspaceRefusedEntry, WorkspaceScanRefusal,
        WorkspaceScanSummary, WORKSPACE_CHANGES_KEY, WORKSPACE_CHANGES_VERSION,
    };
    use pet_kernel::event::{ErrorClass, Outcome, TargetKind, VersionState};
    use pet_kernel::ports::{PreparedCall, TargetObservation, ToolExecution};

    fn prepared(tool_name: &str, observation: Option<TargetObservation>) -> PreparedCall {
        PreparedCall {
            operation_id: "operation:test".into(),
            tool_name: tool_name.into(),
            tool_implementation_version: "1".into(),
            arguments: serde_json::json!({}),
            arguments_digest: "digest".into(),
            target: pet_kernel::event::ToolTarget {
                target_kind: TargetKind::Unknown,
                normalized_target: None,
                version_state: Some(VersionState::Unknown),
                target_version: None,
            },
            observation,
            exec: None,
            question: None,
        }
    }

    /// Command/merge facts bind the first known state of each changed path: a new file is
    /// Missing, a modified or deleted one is an explicitly unavailable original whose only
    /// old fact is the pre-change digest (never the command's result bytes).
    #[test]
    fn command_workspace_changes_bind_missing_and_previous_digest_not_current_bytes() {
        use super::execution_baseline_bindings;
        use crate::runner::fish_review::BaselineState;

        let root = temp_pre_image_dir("command-bindings");
        let root_display = pet_kernel::paths::display_path(&root);
        let added = pet_kernel::paths::display_path(&root.join("new.txt"));
        let modified = pet_kernel::paths::display_path(&root.join("modified.txt"));
        let removed = pet_kernel::paths::display_path(&root.join("removed.txt"));
        let changes = WorkspaceChanges {
            version: WORKSPACE_CHANGES_VERSION.to_string(),
            tool: "exec.run".into(),
            operation_id: "operation:test".into(),
            root: root_display.clone(),
            before: scan_summary(2, false, 0),
            after: scan_summary(2, false, 0),
            added: vec![pet_kernel::artifacts::WorkspaceFileFingerprint {
                path: added.clone(),
                sha256: "sha256:after-new".into(),
                bytes: 9,
            }],
            modified: vec![WorkspaceFileChange {
                path: modified.clone(),
                sha256: "sha256:after-43".into(),
                bytes: 2,
                previous_sha256: Some("sha256:before-42".into()),
                previous_bytes: Some(2),
            }],
            removed: vec![pet_kernel::artifacts::WorkspaceFileFingerprint {
                path: removed.clone(),
                sha256: "sha256:before-gone".into(),
                bytes: 5,
            }],
            refused: Vec::new(),
            complete: true,
        };
        let mut execution = ToolExecution::succeeded("ran", Vec::new());
        execution.side_effect_started = true;
        execution.details = Some(serde_json::json!({
            WORKSPACE_CHANGES_KEY: changes,
        }));
        let bindings = execution_baseline_bindings(&root_display, &execution);
        let find = |path: &str| {
            bindings
                .iter()
                .find(|binding| binding.path == path)
                .unwrap_or_else(|| panic!("missing binding for {path}: {bindings:?}"))
        };
        let added_binding = find(&added);
        assert_eq!(added_binding.state, BaselineState::Missing);
        assert!(!added_binding.in_place);
        assert!(added_binding.digest.is_none());
        let modified_binding = find(&modified);
        assert_eq!(modified_binding.state, BaselineState::Unavailable);
        assert!(modified_binding.in_place);
        assert_eq!(
            modified_binding.digest.as_deref(),
            Some("sha256:before-42"),
            "only the pre-change digest is known; the command's result bytes are not an original"
        );
        assert!(modified_binding.content.is_empty());
        let removed_binding = find(&removed);
        assert_eq!(removed_binding.state, BaselineState::Unavailable);
        assert!(removed_binding.in_place);
        assert_eq!(
            removed_binding.digest.as_deref(),
            Some("sha256:before-gone")
        );
        assert!(removed_binding.content.is_empty());
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn failed_exec_run_that_changed_a_file_still_advances_the_workspace_candidate() {
        let registry = pet_tools::registry(std::path::Path::new("."));
        let descriptor = registry
            .get("exec.run")
            .expect("exec.run descriptor")
            .descriptor();
        let changes = WorkspaceChanges {
            version: WORKSPACE_CHANGES_VERSION.to_string(),
            tool: "exec.run".into(),
            operation_id: "operation:test".into(),
            root: "/workspace".into(),
            before: WorkspaceScanSummary {
                files: 1,
                bytes: 3,
                truncated: false,
                refused: 0,
                duration_ms: 0,
            },
            after: WorkspaceScanSummary {
                files: 1,
                bytes: 4,
                truncated: false,
                refused: 0,
                duration_ms: 0,
            },
            added: Vec::new(),
            modified: vec![WorkspaceFileChange {
                path: "/workspace/note.txt".into(),
                sha256: "sha256:after".into(),
                bytes: 4,
                previous_sha256: Some("sha256:before".into()),
                previous_bytes: Some(3),
            }],
            removed: Vec::new(),
            refused: Vec::new(),
            complete: true,
        };
        let mut execution = ToolExecution::succeeded("wrote then exited 1", Vec::new());
        execution.outcome = Outcome::Failed;
        execution.error_class = Some(ErrorClass::ExternalError);
        execution.side_effect_started = true;
        execution.details = Some(serde_json::json!({
            WORKSPACE_CHANGES_KEY: changes,
        }));
        assert_eq!(
            workspace_change(&prepared("exec.run", None), &descriptor, &execution, &[], false),
            WorkspaceChange::Observed,
            "a failed exec.run whose workspace scan shows a changed file must invalidate the review"
        );
    }

    #[test]
    fn failed_write_with_unchanged_bytes_does_not_advance_the_workspace_candidate() {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-workspace-candidate-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        std::fs::create_dir_all(&root).unwrap();
        let path = root.join("note.txt");
        std::fs::write(&path, "same").unwrap();
        let digest = pet_kernel::canonical::sha256_digest(b"same");
        let observation = TargetObservation {
            normalized: pet_kernel::paths::display_path(&path),
            target_kind: TargetKind::File,
            version_state: VersionState::Present,
            version: Some(digest.clone()),
            object_identity: None,
        };
        let registry = pet_tools::registry(std::path::Path::new("."));
        let descriptor = registry
            .get("fs.write")
            .expect("fs.write descriptor")
            .descriptor();
        let mut execution = ToolExecution::succeeded("failed", Vec::new());
        execution.outcome = Outcome::Failed;
        execution.error_class = Some(ErrorClass::ExternalError);
        execution.side_effect_started = true;
        assert_eq!(
            workspace_change(
                &prepared("fs.write", Some(observation)),
                &descriptor,
                &execution,
                &[],
                false
            ),
            WorkspaceChange::ProvenUnchanged
        );
        let changed_observation = TargetObservation {
            normalized: pet_kernel::paths::display_path(&path),
            target_kind: TargetKind::File,
            version_state: VersionState::Present,
            version: Some(pet_kernel::canonical::sha256_digest(b"before")),
            object_identity: None,
        };
        std::fs::write(&path, "after").unwrap();
        assert_eq!(
            workspace_change(
                &prepared("fs.write", Some(changed_observation)),
                &descriptor,
                &execution,
                &[],
                false
            ),
            WorkspaceChange::Observed,
            "a failed write that actually left different bytes invalidates the review"
        );
        let _ = std::fs::remove_dir_all(root);
    }

    fn scan_summary(files: usize, truncated: bool, refused: usize) -> WorkspaceScanSummary {
        WorkspaceScanSummary {
            files,
            bytes: 0,
            truncated,
            refused,
            duration_ms: 0,
        }
    }

    fn exec_with_changes(
        changes: WorkspaceChanges,
        side_effect_started: bool,
        details_extra: serde_json::Value,
    ) -> ToolExecution {
        let mut execution = ToolExecution::succeeded("probe", Vec::new());
        execution.side_effect_started = side_effect_started;
        let mut details = details_extra;
        details[WORKSPACE_CHANGES_KEY] = serde_json::to_value(changes).expect("block");
        execution.details = Some(details);
        execution
    }

    /// A cut-short or refused scan with an empty change list is not a proof that the
    /// workspace stayed still: it cannot keep the previous review candidate.
    #[test]
    fn incomplete_workspace_evidence_is_not_read_as_unchanged() {
        let registry = pet_tools::registry(std::path::Path::new("."));
        let descriptor = registry
            .get("exec.run")
            .expect("exec.run descriptor")
            .descriptor();
        let empty_lists = || WorkspaceChanges {
            version: WORKSPACE_CHANGES_VERSION.to_string(),
            tool: "exec.run".into(),
            operation_id: "operation:test".into(),
            root: "/workspace".into(),
            before: scan_summary(1, false, 0),
            after: scan_summary(1, false, 0),
            added: Vec::new(),
            modified: Vec::new(),
            removed: Vec::new(),
            refused: Vec::new(),
            complete: true,
        };
        let mut truncated = empty_lists();
        truncated.complete = false;
        truncated.after.truncated = true;
        assert_eq!(
            workspace_change(
                &prepared("exec.run", None),
                &descriptor,
                &exec_with_changes(truncated, true, serde_json::json!({})),
                &[],
                false
            ),
            WorkspaceChange::InsufficientCoverage
        );

        let mut refused = empty_lists();
        refused.complete = true;
        refused.after.refused = 1;
        refused.refused = vec![WorkspaceRefusedEntry {
            path: "/workspace/big.bin".into(),
            reason: WorkspaceScanRefusal::TooLarge,
        }];
        assert_eq!(
            workspace_change(
                &prepared("exec.run", None),
                &descriptor,
                &exec_with_changes(refused, true, serde_json::json!({})),
                &[],
                false
            ),
            WorkspaceChange::InsufficientCoverage,
            "a refused file leaves the scan unable to prove the tree did not move"
        );
    }

    /// A complete scan that lists no change is a proof, so a verifying command does not
    /// manufacture another review; committed merge facts still win over an empty scan.
    #[test]
    fn complete_unchanged_evidence_keeps_the_candidate_and_committed_merge_facts_win() {
        let registry = pet_tools::registry(std::path::Path::new("."));
        let exec = registry.get("exec.run").unwrap().descriptor();
        let mut merge = exec.clone();
        merge.name = "task.merge".into();
        let unchanged = WorkspaceChanges {
            version: WORKSPACE_CHANGES_VERSION.to_string(),
            tool: "exec.run".into(),
            operation_id: "operation:test".into(),
            root: "/workspace".into(),
            before: scan_summary(1, false, 0),
            after: scan_summary(1, false, 0),
            added: Vec::new(),
            modified: Vec::new(),
            removed: Vec::new(),
            refused: Vec::new(),
            complete: true,
        };
        assert_eq!(
            workspace_change(
                &prepared("exec.run", None),
                &exec,
                &exec_with_changes(unchanged.clone(), true, serde_json::json!({})),
                &[],
                false
            ),
            WorkspaceChange::ProvenUnchanged,
            "a verification command that scanned completely and changed nothing stays unchanged"
        );

        let committed = workspace_change(
            &prepared("task.merge", None),
            &merge,
            &exec_with_changes(
                unchanged.clone(),
                true,
                serde_json::json!({"written": ["/workspace/zzz.txt"], "deleted": []}),
            ),
            &[],
            false,
        );
        assert_eq!(
            committed,
            WorkspaceChange::Observed,
            "committed merge written/deleted paths are positive facts even when the scan is empty"
        );
        assert_eq!(
            workspace_change(
                &prepared("task.merge", None),
                &merge,
                &exec_with_changes(unchanged.clone(), true, serde_json::json!({})),
                &[],
                false
            ),
            WorkspaceChange::Observed,
            "a merge that began its side effect is a direct mutation fact even with an empty scan"
        );
        assert_eq!(
            workspace_change(
                &prepared("task.merge", None),
                &merge,
                &exec_with_changes(unchanged, false, serde_json::json!({})),
                &[],
                false
            ),
            WorkspaceChange::ProvenUnchanged,
            "a merge that never began its side effect changed nothing"
        );
    }

    /// A tracked deliverable inside a directory the broad scan skips is still compared by
    /// its own before/after fingerprint: a change is observed, an unchanged file proof.
    #[test]
    fn tracked_skipped_path_change_is_observed_and_unchanged_is_proven() {
        use super::{fingerprint_workspace_path, PathFingerprint};
        let root = std::env::temp_dir().join(format!(
            "pet-loop-tracked-skipped-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let target = root.join("target").join("report.txt");
        std::fs::create_dir_all(target.parent().unwrap()).unwrap();
        std::fs::write(&target, "before").unwrap();
        let path = pet_kernel::paths::display_path(&target);
        let before = vec![(path.clone(), fingerprint_workspace_path(&path))];
        assert_eq!(
            before[0].1,
            PathFingerprint::Digest(pet_kernel::canonical::sha256_digest(b"before"))
        );
        let registry = pet_tools::registry(std::path::Path::new("."));
        let exec = registry.get("exec.run").unwrap().descriptor();
        let unchanged_scan = WorkspaceChanges {
            version: WORKSPACE_CHANGES_VERSION.to_string(),
            tool: "exec.run".into(),
            operation_id: "operation:test".into(),
            root: pet_kernel::paths::display_path(&root),
            before: scan_summary(0, false, 0),
            after: scan_summary(0, false, 0),
            added: Vec::new(),
            modified: Vec::new(),
            removed: Vec::new(),
            refused: Vec::new(),
            complete: true,
        };
        let execution = exec_with_changes(unchanged_scan, true, serde_json::json!({}));
        assert_eq!(
            workspace_change(
                &prepared("exec.run", None),
                &exec,
                &execution,
                &before,
                false
            ),
            WorkspaceChange::ProvenUnchanged,
            "an unchanged tracked path inside a skipped directory stays unchanged"
        );
        std::fs::write(&target, "after").unwrap();
        assert_eq!(
            workspace_change(&prepared("exec.run", None), &exec, &execution, &before, false),
            WorkspaceChange::Observed,
            "a changed tracked path inside a skipped directory is observed even though the scan skipped it"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn overflow_does_not_turn_a_not_started_exec_into_insufficient_coverage() {
        let registry = pet_tools::registry(std::path::Path::new("."));
        let exec = registry
            .get("exec.run")
            .expect("exec.run descriptor")
            .descriptor();
        let execution =
            ToolExecution::not_started(ErrorClass::InvalidInput, "refused before start");
        assert!(!execution.side_effect_started);
        assert!(execution.details.is_none());
        assert_eq!(
            workspace_change(&prepared("exec.run", None), &exec, &execution, &[], true),
            WorkspaceChange::ProvenUnchanged,
            "an execution that never started cannot have changed a tracked deliverable"
        );
    }

    #[test]
    fn a_long_tracked_path_in_a_skipped_directory_detects_a_real_modification() {
        use super::review_workspace_baseline;
        use crate::runner::fish_review::ReviewState;

        let root = std::env::temp_dir().join(format!(
            "pet-loop-long-tracked-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let mut relative = String::from("target");
        while pet_kernel::paths::display_path(&root.join(&relative))
            .chars()
            .count()
            <= 520
        {
            relative.push('/');
            relative.push_str(&"segment".repeat(6));
        }
        relative.push_str("/report.txt");
        let target = root.join(&relative);
        std::fs::create_dir_all(target.parent().expect("long parent")).expect("long dirs");
        std::fs::write(&target, "before").expect("seed long file");
        let target_display = pet_kernel::paths::display_path(&target);
        assert!(
            target_display.chars().count() > 512,
            "fixture path must exceed the 512-char display bound: {}",
            target_display.chars().count()
        );
        let root_display = pet_kernel::paths::display_path(&root);
        let registry = pet_tools::registry(std::path::Path::new("."));
        let exec = registry
            .get("exec.run")
            .expect("exec.run descriptor")
            .descriptor();
        let empty_scan = WorkspaceChanges {
            version: WORKSPACE_CHANGES_VERSION.to_string(),
            tool: "exec.run".into(),
            operation_id: "operation:test".into(),
            root: root_display.clone(),
            before: scan_summary(0, false, 0),
            after: scan_summary(0, false, 0),
            added: Vec::new(),
            modified: Vec::new(),
            removed: Vec::new(),
            refused: Vec::new(),
            complete: true,
        };
        let execution = exec_with_changes(empty_scan, true, serde_json::json!({}));

        for (label, state) in [
            (
                "declared",
                ReviewState::with_tracked_paths(std::iter::once(target_display.clone())),
            ),
            ("changed", {
                let mut state = ReviewState::default();
                state.note_changed_paths([(target_display.as_str(), false)]);
                state
            }),
        ] {
            std::fs::write(&target, "before").expect("reset long file");
            let baseline = review_workspace_baseline(&root_display, state.tracked_paths());
            std::fs::write(&target, "after").expect("modify long file");
            assert_eq!(
                workspace_change(
                    &prepared("exec.run", None),
                    &exec,
                    &execution,
                    &baseline,
                    state.has_tracked_overflow()
                ),
                WorkspaceChange::Observed,
                "{label}: a real long-path modification inside a skipped directory must be observed"
            );
        }

        let over_limit = "a".repeat(9_000);
        let mut overflow = ReviewState::default();
        overflow.note_changed_paths([(over_limit.as_str(), false)]);
        assert!(
            overflow.has_tracked_overflow(),
            "a path that cannot be retained in full must mark coverage insufficient"
        );
        assert_eq!(
            workspace_change(
                &prepared("exec.run", None),
                &exec,
                &execution,
                &[],
                overflow.has_tracked_overflow()
            ),
            WorkspaceChange::InsufficientCoverage
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The review candidate only advances for observed changes or insufficient coverage.
    #[test]
    fn workspace_evidence_advances_the_review_candidate_only_when_change_is_not_ruled_out() {
        let mut state = crate::runner::fish_review::ReviewState::default();
        let prepared = prepared("exec.run", None);
        assert_eq!(state.candidate().workspace_version, 0);
        assert!(!apply_workspace_evidence(
            &mut state,
            &prepared,
            WorkspaceChange::ProvenUnchanged
        ));
        assert_eq!(state.candidate().workspace_version, 0);
        assert!(!state.review_due());

        assert!(apply_workspace_evidence(
            &mut state,
            &prepared,
            WorkspaceChange::InsufficientCoverage
        ));
        assert_eq!(state.candidate().workspace_version, 1);
        assert!(state.review_due());
        let reviewed = state.candidate();
        assert!(state.mark_reviewed(reviewed));

        assert!(!apply_workspace_evidence(
            &mut state,
            &prepared,
            WorkspaceChange::ProvenUnchanged
        ));
        assert_eq!(state.candidate().workspace_version, 1);
        assert!(!state.review_due());

        assert!(apply_workspace_evidence(
            &mut state,
            &prepared,
            WorkspaceChange::Observed
        ));
        assert_eq!(state.candidate().workspace_version, 2);
        assert!(state.review_due());
    }

    /// Incomplete-scan additions are not proof that a file did not exist before the
    /// execution: they stay unavailable and never emit the new-file (inPlace:false,
    /// bytes:0) shape. A later tracked old-digest binding wins over that weaker binding.
    #[test]
    fn incomplete_scan_added_is_unavailable_existence_unknown_and_tracked_digest_wins() {
        use super::execution_baseline_bindings;
        use crate::runner::fish_review::BaselineState;

        let root = temp_pre_image_dir("incomplete-added");
        let root_display = pet_kernel::paths::display_path(&root);
        let path = format!("{root_display}/big-output.bin");
        let changes = WorkspaceChanges {
            version: WORKSPACE_CHANGES_VERSION.to_string(),
            tool: "exec.run".into(),
            operation_id: "operation:test".into(),
            root: root_display.clone(),
            before: scan_summary(0, false, 1),
            after: scan_summary(1, false, 0),
            added: vec![pet_kernel::artifacts::WorkspaceFileFingerprint {
                path: path.clone(),
                sha256: "sha256:after-small".into(),
                bytes: 1,
            }],
            modified: Vec::new(),
            removed: Vec::new(),
            refused: vec![pet_kernel::artifacts::WorkspaceRefusedEntry {
                path: path.clone(),
                reason: pet_kernel::artifacts::WorkspaceScanRefusal::TooLarge,
            }],
            complete: false,
        };
        let mut execution = ToolExecution::succeeded("ran", Vec::new());
        execution.side_effect_started = true;
        execution.details = Some(serde_json::json!({
            WORKSPACE_CHANGES_KEY: changes,
        }));
        let bindings = execution_baseline_bindings(&root_display, &execution);
        let added = bindings
            .iter()
            .find(|binding| super::same_workspace_path(&binding.path, &path))
            .expect("incomplete added path keeps a metadata binding");
        assert_eq!(added.state, BaselineState::Unavailable, "{added:?}");
        assert!(
            added.in_place,
            "uncertain existence must never assert a new file: {added:?}"
        );
        assert!(
            added.in_place || added.bytes != 0,
            "the new-file signature (inPlace:false, bytes:0) is forbidden for an uncertain added entry: {added:?}"
        );
        assert!(added.digest.is_none());
        assert!(added.content.is_empty());

        let old_digest = pet_kernel::canonical::sha256_digest(b"original-17mib");
        let mut state = crate::runner::fish_review::ReviewState::default();
        for binding in bindings {
            state.bind_original_baseline(binding);
        }
        state.bind_original_baseline(crate::runner::fish_review::PathBaseline {
            path: path.clone(),
            state: BaselineState::Unavailable,
            digest: Some(old_digest.clone()),
            bytes: 0,
            content: Vec::new(),
            truncated: false,
            in_place: true,
        });
        let baselines = state.original_baselines();
        assert_eq!(baselines.len(), 1, "one path identity keeps one baseline");
        assert_eq!(baselines[0].digest.as_deref(), Some(old_digest.as_str()));
        let _ = std::fs::remove_dir_all(&root);
    }

    #[cfg(windows)]
    #[test]
    fn same_identity_added_and_removed_keeps_the_removed_old_digest() {
        use super::execution_baseline_bindings;
        use crate::runner::fish_review::BaselineState;

        let root = temp_pre_image_dir("case-rename-binding");
        let root_display = pet_kernel::paths::display_path(&root);
        let old = format!("{root_display}/Notes.md");
        let new = format!("{root_display}/notes.md");
        let changes = WorkspaceChanges {
            version: WORKSPACE_CHANGES_VERSION.to_string(),
            tool: "exec.run".into(),
            operation_id: "operation:test".into(),
            root: root_display.clone(),
            before: scan_summary(1, false, 0),
            after: scan_summary(1, false, 0),
            added: vec![pet_kernel::artifacts::WorkspaceFileFingerprint {
                path: new.clone(),
                sha256: "sha256:after".into(),
                bytes: 6,
            }],
            modified: Vec::new(),
            removed: vec![pet_kernel::artifacts::WorkspaceFileFingerprint {
                path: old.clone(),
                sha256: "sha256:before".into(),
                bytes: 5,
            }],
            refused: Vec::new(),
            complete: true,
        };
        let mut execution = ToolExecution::succeeded("ran", Vec::new());
        execution.side_effect_started = true;
        execution.details = Some(serde_json::json!({
            WORKSPACE_CHANGES_KEY: changes,
        }));
        let bindings = execution_baseline_bindings(&root_display, &execution);
        assert_eq!(
            bindings.len(),
            1,
            "same identity rename keeps one binding: {bindings:?}"
        );
        assert_eq!(bindings[0].state, BaselineState::Unavailable);
        assert_eq!(
            bindings[0].digest.as_deref(),
            Some("sha256:before"),
            "removed old digest must not be overwritten by added"
        );
        assert!(bindings[0].in_place);
        assert_eq!(bindings[0].bytes, 5);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn insufficient_coverage_advances_the_candidate_without_claiming_a_file_change() {
        use super::apply_workspace_evidence;
        use crate::runner::fish_review::{HostExecObservation, ReviewState};

        let mut state = ReviewState::default();
        state.note_host_observation(HostExecObservation {
            operation_id: "operation:exec-1".into(),
            argv: vec!["python".into(), "-m".into(), "http.server".into()],
            cwd: None,
            exit_code: Some(0),
            outcome: "succeeded".into(),
            output_digest: None,
            output_preview: String::new(),
            verification_candidate: true,
            recorded_at: "2026-12-24T00:00:00Z".into(),
        });
        let prepared = prepared("exec.start", None);
        assert!(apply_workspace_evidence(
            &mut state,
            &prepared,
            WorkspaceChange::InsufficientCoverage
        ));
        assert!(
            state.review_due(),
            "insufficient coverage still invalidates an old review candidate"
        );
        assert!(
            !state.workspace_changed_after_last_execution(),
            "read-only or unscanned execution coverage must not claim a real file change"
        );

        assert!(apply_workspace_evidence(
            &mut state,
            &prepared,
            WorkspaceChange::Observed
        ));
        assert!(
            state.workspace_changed_after_last_execution(),
            "an observed real workspace change after the recorded execution is freshness evidence"
        );
    }

    #[test]
    fn cross_operation_bindings_never_replace_the_first_original_but_same_operation_can_upgrade() {
        use crate::runner::fish_review::{BaselineState, PathBaseline, ReviewState};

        let mut state = ReviewState::default();
        let path = "/workspace/notes.md".to_string();
        state.bind_original_baseline_in(
            "operation:exec-1",
            PathBaseline {
                path: path.clone(),
                state: BaselineState::Unavailable,
                digest: Some("sha256:42".into()),
                bytes: 0,
                content: Vec::new(),
                truncated: true,
                in_place: true,
            },
        );
        state.bind_original_baseline_in(
            "operation:write-2",
            PathBaseline {
                path: path.clone(),
                state: BaselineState::Missing,
                digest: None,
                bytes: 0,
                content: Vec::new(),
                truncated: false,
                in_place: false,
            },
        );
        state.bind_original_baseline_in(
            "operation:write-2",
            PathBaseline {
                path: path.clone(),
                state: BaselineState::Unavailable,
                digest: Some("sha256:43".into()),
                bytes: 0,
                content: Vec::new(),
                truncated: false,
                in_place: true,
            },
        );
        let baselines = state.original_baselines();
        assert_eq!(baselines.len(), 1);
        assert_eq!(baselines[0].state, BaselineState::Unavailable);
        assert_eq!(
            baselines[0].digest.as_deref(),
            Some("sha256:42"),
            "a later operation's Missing or intermediate digest must not rewrite the first binding"
        );

        let mut upgrade = ReviewState::default();
        let other = "/workspace/big.md".to_string();
        upgrade.bind_original_baseline_in(
            "operation:exec-1",
            PathBaseline {
                path: other.clone(),
                state: BaselineState::Unavailable,
                digest: None,
                bytes: 0,
                content: Vec::new(),
                truncated: false,
                in_place: true,
            },
        );
        upgrade.bind_original_baseline_in(
            "operation:exec-1",
            PathBaseline {
                path: other,
                state: BaselineState::Unavailable,
                digest: Some("sha256:18mib".into()),
                bytes: 0,
                content: Vec::new(),
                truncated: false,
                in_place: true,
            },
        );
        assert_eq!(
            upgrade.original_baselines()[0].digest.as_deref(),
            Some("sha256:18mib"),
            "stronger evidence inside the same operation still merges into the first binding"
        );
    }

    #[test]
    fn added_after_an_incomplete_scan_history_is_unavailable_while_normal_added_stays_missing() {
        use super::{missing_baseline, ExecutionScanCoverage};
        use crate::runner::fish_review::{BaselineState, ReviewState};

        let mut history = ReviewState::default();
        history.note_execution_side_effect(ExecutionScanCoverage {
            complete: false,
            truncated: false,
            has_scan: true,
            refused_paths: vec![super::path_identity("/workspace/movie.bin")],
        });
        history.bind_original_baseline_in(
            "operation:exec-2",
            missing_baseline("/workspace/notes.md".to_string()),
        );
        let baseline = &history.original_baselines()[0];
        assert_eq!(
            baseline.state,
            BaselineState::Unavailable,
            "a removal could have been omitted by the earlier incomplete scan: {baseline:?}"
        );
        assert!(baseline.in_place);
        assert!(baseline.content.is_empty());

        let mut clean = ReviewState::default();
        clean.note_execution_side_effect(ExecutionScanCoverage {
            complete: true,
            truncated: false,
            has_scan: true,
            refused_paths: Vec::new(),
        });
        clean.bind_original_baseline_in(
            "operation:exec-1",
            missing_baseline("/workspace/new.md".to_string()),
        );
        assert_eq!(
            clean.original_baselines()[0].state,
            BaselineState::Missing,
            "a complete, refusal-free scan still proves a genuinely new added file"
        );
        assert!(!clean.original_baselines()[0].in_place);
    }

    #[test]
    fn refusal_only_scan_keeps_capture_for_covered_unchanged_file_and_downgrades_missing_or_refused(
    ) {
        use super::{execution_scan_coverage, path_identity};
        use crate::runner::fish_review::{BaselineState, ReviewState};
        use pet_kernel::artifacts::{WorkspaceChanges, WorkspaceRefusedEntry};

        let root = temp_pre_image_dir("refusal-only-capture");
        let root_display = pet_kernel::paths::display_path(&root);
        let notes = root.join("notes.md");
        std::fs::write(&notes, "42").unwrap();
        let refused_file = root.join("movie.bin");
        std::fs::write(&refused_file, "42").unwrap();
        let missing = root.join("fresh.md");
        let notes_display = pet_kernel::paths::display_path(&notes);
        let refused_display = pet_kernel::paths::display_path(&refused_file);
        let missing_display = pet_kernel::paths::display_path(&missing);
        let changes = WorkspaceChanges {
            version: WORKSPACE_CHANGES_VERSION.to_string(),
            tool: "exec.run".into(),
            operation_id: "operation:test".into(),
            root: root_display.clone(),
            before: scan_summary(1, false, 1),
            after: scan_summary(1, false, 1),
            added: Vec::new(),
            modified: Vec::new(),
            removed: Vec::new(),
            refused: vec![WorkspaceRefusedEntry {
                path: refused_display.clone(),
                reason: pet_kernel::artifacts::WorkspaceScanRefusal::TooLarge,
            }],
            complete: false,
        };
        let mut execution = ToolExecution::succeeded("ran", Vec::new());
        execution.side_effect_started = true;
        execution.details = Some(serde_json::json!({
            WORKSPACE_CHANGES_KEY: changes,
        }));
        let coverage = execution_scan_coverage(&execution);
        assert!(!coverage.complete && !coverage.truncated && coverage.has_scan);
        assert_eq!(
            coverage.refused_paths,
            vec![path_identity(&refused_display)]
        );

        let registry = pet_tools::registry(std::path::Path::new("."));
        let descriptor = registry.get("fs.write").unwrap().descriptor();
        let mut state = ReviewState::default();
        state.note_execution_side_effect(coverage);
        for path in [&notes_display, &missing_display, &refused_display] {
            state.capture_original_baseline(&root_display, &prepared_write_to(path), &descriptor);
        }
        let find = |path: &str| {
            state
                .original_baselines()
                .iter()
                .find(|baseline| super::same_workspace_path(&baseline.path, path))
                .unwrap_or_else(|| {
                    panic!("missing baseline {path}: {:?}", state.original_baselines())
                })
        };
        let notes_baseline = find(&notes_display);
        assert_eq!(
            notes_baseline.state,
            BaselineState::Captured,
            "{notes_baseline:?}"
        );
        assert_eq!(notes_baseline.content, b"42");
        assert_eq!(
            notes_baseline.digest.as_deref(),
            Some(pet_kernel::canonical::sha256_digest(b"42").as_str())
        );
        let missing_baseline = find(&missing_display);
        assert_eq!(missing_baseline.state, BaselineState::Unavailable);
        assert!(missing_baseline.content.is_empty() && missing_baseline.in_place);
        let refused_baseline = find(&refused_display);
        assert_eq!(refused_baseline.state, BaselineState::Unavailable);
        assert!(refused_baseline.content.is_empty() && refused_baseline.in_place);
        let _ = std::fs::remove_dir_all(&root);
    }

    fn temp_pre_image_dir(label: &str) -> std::path::PathBuf {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-pre-image-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        root
    }

    #[test]
    fn six_hundred_changed_paths_stay_linear_and_keep_complete_identity_accounting() {
        use super::execution_baseline_bindings;
        use crate::runner::fish_review::ReviewState;
        use std::time::{Duration, Instant};

        let root = temp_pre_image_dir("perf-600");
        let root_display = pet_kernel::paths::display_path(&root);
        let paths: Vec<String> = (0..600)
            .map(|index| format!("{root_display}/assets/chunk-{index:04}.txt"))
            .collect();
        let changes = WorkspaceChanges {
            version: WORKSPACE_CHANGES_VERSION.to_string(),
            tool: "exec.run".into(),
            operation_id: "operation:test".into(),
            root: root_display.clone(),
            before: scan_summary(600, false, 0),
            after: scan_summary(600, false, 0),
            added: Vec::new(),
            modified: paths
                .iter()
                .map(|path| WorkspaceFileChange {
                    path: path.clone(),
                    sha256: "sha256:new".into(),
                    bytes: 1,
                    previous_sha256: Some("sha256:old".into()),
                    previous_bytes: Some(1),
                })
                .collect(),
            removed: Vec::new(),
            refused: Vec::new(),
            complete: true,
        };
        let execution = exec_with_changes(changes, true, serde_json::json!({}));
        let started = Instant::now();
        super::normalize_probe::reset();
        let bindings = execution_baseline_bindings(&root_display, &execution);
        assert_eq!(bindings.len(), 600);
        let mut state = ReviewState::default();
        for binding in &bindings {
            state.bind_original_baseline(binding.clone());
        }
        state.note_changed_paths(paths.iter().map(|path| (path.as_str(), true)));
        state.note_changed_paths(paths.iter().rev().map(|path| (path.as_str(), true)));
        for binding in bindings.iter().rev() {
            state.bind_original_baseline(binding.clone());
        }
        let elapsed = started.elapsed();

        assert_eq!(state.changed_paths_total(), 600);
        assert_eq!(state.changed_paths_dropped(), 584);
        assert_eq!(state.changed_paths_display().len(), 16);
        assert_eq!(
            state.delivery_paths().len(),
            600,
            "delivery_paths keeps every distinct path identity"
        );
        assert_eq!(state.original_baselines_total(), 600);
        assert_eq!(state.original_baselines().len(), 600);
        assert!(state
            .original_baselines()
            .iter()
            .all(|baseline| baseline.digest.as_deref() == Some("sha256:old")));
        assert!(
            super::normalize_probe::count() <= 32,
            "600 changed paths must not re-normalize pairwise: {} canonicalize calls",
            super::normalize_probe::count()
        );
        assert!(
            elapsed < Duration::from_millis(500),
            "600 changed paths and 600 baseline bindings must stay linear, took {elapsed:?}"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    fn prepared_write_to(path: &str) -> PreparedCall {
        let observation = TargetObservation {
            normalized: path.to_string(),
            target_kind: TargetKind::File,
            version_state: VersionState::Present,
            version: None,
            object_identity: None,
        };
        prepared("fs.write", Some(observation))
    }

    #[test]
    fn pre_image_captures_original_before_in_place_overwrite_and_keeps_first_version() {
        use super::capture_path_baseline;
        use crate::runner::fish_review::BaselineState;

        let root = temp_pre_image_dir("overwrite");
        let path = root.join("notes.md");
        std::fs::write(&path, "original").unwrap();
        let display = pet_kernel::paths::display_path(&path);
        let root_display = pet_kernel::paths::display_path(&root);
        let registry = pet_tools::registry(std::path::Path::new("."));
        let descriptor = registry.get("fs.write").unwrap().descriptor();
        let prepared = prepared_write_to(&display);

        let mut state = crate::runner::fish_review::ReviewState::default();
        state.record(&prepared);
        state.capture_original_baseline(&root_display, &prepared, &descriptor);
        std::fs::write(&path, "rewritten").unwrap();
        state.capture_original_baseline(&root_display, &prepared, &descriptor);

        let baselines = state.original_baselines();
        assert_eq!(
            baselines.len(),
            1,
            "same path first version is captured once"
        );
        let baseline = &baselines[0];
        assert_eq!(baseline.state, BaselineState::Captured);
        assert!(baseline.in_place);
        assert_eq!(baseline.content, b"original");
        assert_eq!(baseline.bytes, 8);
        assert!(!baseline.truncated);
        assert_eq!(
            baseline.digest.as_deref(),
            Some(pet_kernel::canonical::sha256_digest(b"original").as_str())
        );
        // Direct capture sees the current bytes; the state kept the first version.
        assert_eq!(capture_path_baseline(&display).content, b"rewritten");
        let _ = std::fs::remove_dir_all(&root);
    }

    /// A command (or merge) already wrote the intermediate bytes. The later direct write
    /// must not capture those bytes and call them the original: the first known change to
    /// the path binds it, and a pre-image cannot be filled in from later bytes.
    #[test]
    fn a_command_changed_path_is_not_captured_as_original_by_a_later_write() {
        use crate::runner::fish_review::BaselineState;

        let root = temp_pre_image_dir("command-then-write");
        let path = root.join("notes.md");
        std::fs::write(&path, "42").unwrap();
        let display = pet_kernel::paths::display_path(&path);
        let root_display = pet_kernel::paths::display_path(&root);
        let registry = pet_tools::registry(std::path::Path::new("."));
        let descriptor = registry.get("fs.write").unwrap().descriptor();
        let prepared = prepared_write_to(&display);

        let mut state = crate::runner::fish_review::ReviewState::default();
        // The exec.run/merge settlement noted the changed path after it had already
        // replaced 42 with 43. The later fs.write pre-image capture runs here.
        state.note_changed_paths([(display.as_str(), true)]);
        std::fs::write(&path, "43").unwrap();
        state.capture_original_baseline(&root_display, &prepared, &descriptor);

        let baseline = state
            .original_baselines()
            .iter()
            .find(|baseline| super::same_workspace_path(&baseline.path, &display))
            .expect("the first known change keeps a path binding");
        assert_ne!(
            baseline.state,
            BaselineState::Captured,
            "the intermediate bytes must not be reported as the captured original: {baseline:?}"
        );
        assert_ne!(
            baseline.content,
            b"43".to_vec(),
            "the command's later bytes must never become the original baseline"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The complete path identity list feeding the host delivery probe is not the bounded
    /// reviewer display list: the 17th changed HTML path must still be available to the
    /// probe even though `changed_paths` keeps only 16 entries.
    #[test]
    fn delivery_paths_keep_the_seventeenth_changed_path_while_changed_paths_stay_bounded() {
        let mut state = crate::runner::fish_review::ReviewState::default();
        for index in 1..=16 {
            state.note_changed_paths([(format!("notes/{index:02}.txt").as_str(), true)]);
        }
        state.note_changed_paths([("site/index.html", true)]);

        assert_eq!(
            state.changed_paths_display().len(),
            16,
            "the reviewer display list stays bounded"
        );
        assert!(
            state
                .delivery_paths()
                .iter()
                .any(|path| path.ends_with("site/index.html")),
            "the 17th changed path remains a delivery probe candidate: {:?}",
            state.delivery_paths()
        );
        assert_eq!(state.changed_paths_total(), 17);
        assert_eq!(state.changed_paths_dropped(), 1);
    }

    /// Capacity overflow cannot make a baseline path disappear. The first 16 direct
    /// pre-images keep their bodies; the 17th is retained as an explicit unavailable
    /// metadata entry and counted as dropped.
    #[test]
    fn original_baseline_capacity_keeps_the_seventeenth_path_as_explicit_metadata() {
        let root = temp_pre_image_dir("baseline-capacity");
        let root_display = pet_kernel::paths::display_path(&root);
        let registry = pet_tools::registry(std::path::Path::new("."));
        let descriptor = registry.get("fs.write").unwrap().descriptor();
        let mut state = crate::runner::fish_review::ReviewState::default();
        let mut later = String::new();
        for index in 1..=17 {
            let path = root.join(format!("note{index:02}.md"));
            std::fs::write(&path, format!("original {index}")).unwrap();
            let display = pet_kernel::paths::display_path(&path);
            let prepared = prepared_write_to(&display);
            state.capture_original_baseline(&root_display, &prepared, &descriptor);
            if index == 17 {
                later = display;
            }
        }

        let retained = state
            .original_baselines()
            .iter()
            .find(|baseline| super::same_workspace_path(&baseline.path, &later));
        let retained = retained.expect("the 17th path must not vanish from the baseline list");
        assert_eq!(
            retained.state,
            crate::runner::fish_review::BaselineState::Unavailable
        );
        assert!(retained.in_place);
        assert!(retained.digest.is_none());
        assert!(retained.content.is_empty());
        assert_eq!(state.original_baselines_total(), 17);
        assert_eq!(state.original_baselines_dropped(), 1);
        let _ = std::fs::remove_dir_all(&root);
    }

    /// Host executions keep representative first and latest facts instead of silently
    /// evicting the oldest; a dropped count names the incompleteness.
    #[test]
    fn host_observation_capacity_keeps_the_earliest_and_latest_facts() {
        use crate::runner::fish_review::{HostExecObservation, ReviewState};

        let mut state = ReviewState::default();
        for index in 1..=17 {
            state.note_host_observation(HostExecObservation {
                operation_id: format!("operation:{index}"),
                argv: vec!["python".into(), "-m".into(), "pytest".into()],
                cwd: None,
                exit_code: Some(0),
                outcome: "succeeded".into(),
                output_digest: None,
                output_preview: String::new(),
                verification_candidate: true,
                recorded_at: "2026-12-24T00:00:00Z".into(),
            });
        }
        let ids: Vec<&str> = state
            .host_observations()
            .iter()
            .map(|observation| observation.operation_id.as_str())
            .collect();
        assert_eq!(
            ids.first().copied(),
            Some("operation:1"),
            "the earliest execution (for example the first test run) must survive capacity: {ids:?}"
        );
        assert_eq!(ids.last().copied(), Some("operation:17"));
        assert!(
            ids.contains(&"operation:8"),
            "the first half survives: {ids:?}"
        );
        assert!(
            !ids.contains(&"operation:9"),
            "the middle is the evicted representative: {ids:?}"
        );
        assert!(ids.contains(&"operation:10"));
        assert_eq!(state.host_observations().len(), 16);
        assert_eq!(state.host_observations_total(), 17);
        assert_eq!(state.host_observations_dropped(), 1);
    }

    #[test]
    fn workspace_change_after_exec_marks_freshness_and_a_new_exec_resets_it() {
        use crate::runner::fish_review::{HostExecObservation, ReviewState};

        let host = |id: &str| HostExecObservation {
            operation_id: id.to_string(),
            argv: vec!["python".into(), "-m".into(), "pytest".into()],
            cwd: None,
            exit_code: Some(0),
            outcome: "succeeded".into(),
            output_digest: None,
            output_preview: String::new(),
            verification_candidate: true,
            recorded_at: "2026-12-24T00:00:00Z".into(),
        };
        let mut state = ReviewState::default();
        state.record(&prepared("fs.write", None));
        assert!(
            !state.workspace_changed_after_last_execution(),
            "a write before any recorded execution is not after an execution"
        );
        state.note_host_observation(host("operation:exec-1"));
        assert!(!state.workspace_changed_after_last_execution());
        state.record(&prepared("fs.write", None));
        assert!(
            state.workspace_changed_after_last_execution(),
            "a write after a recorded successful/failed execution makes the earlier execution stale"
        );
        state.record(&prepared("exec.run", None));
        state.note_host_observation(host("operation:exec-2"));
        assert!(
            !state.workspace_changed_after_last_execution(),
            "the newest execution resets freshness; its own change is not after itself"
        );
        state.record(&prepared("task.merge", None));
        assert!(state.workspace_changed_after_last_execution());
        state.note_host_observation(HostExecObservation {
            outcome: "failed".into(),
            exit_code: Some(1),
            ..host("operation:exec-3")
        });
        assert!(
            !state.workspace_changed_after_last_execution(),
            "a newly recorded failed execution is newer than the preceding write"
        );
        state.record(&prepared("fs.write", None));
        assert!(state.workspace_changed_after_last_execution());
    }

    #[test]
    fn new_file_pre_image_is_missing_and_repeated_writes_do_not_replace_it() {
        use crate::runner::fish_review::BaselineState;

        let root = temp_pre_image_dir("missing");
        let path = root.join("created.txt");
        let display = pet_kernel::paths::display_path(&path);
        let root_display = pet_kernel::paths::display_path(&root);
        let registry = pet_tools::registry(std::path::Path::new("."));
        let descriptor = registry.get("fs.write").unwrap().descriptor();
        let prepared = prepared_write_to(&display);
        let mut state = crate::runner::fish_review::ReviewState::default();
        state.capture_original_baseline(&root_display, &prepared, &descriptor);
        std::fs::write(&path, "first draft").unwrap();
        state.capture_original_baseline(&root_display, &prepared, &descriptor);
        std::fs::write(&path, "second draft").unwrap();
        state.capture_original_baseline(&root_display, &prepared, &descriptor);

        let baselines = state.original_baselines();
        assert_eq!(baselines.len(), 1);
        assert_eq!(baselines[0].state, BaselineState::Missing);
        assert!(!baselines[0].in_place);
        assert!(baselines[0].digest.is_none());
        assert!(baselines[0].content.is_empty());
        assert_eq!(baselines[0].bytes, 0);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn large_binary_pre_image_is_bounded_while_digest_covers_the_whole_file() {
        use super::capture_path_baseline;
        use crate::runner::fish_review::BaselineState;

        let root = temp_pre_image_dir("large-binary");
        let path = root.join("blob.bin");
        let mut full: Vec<u8> = (0..(super::PRE_IMAGE_MAX_BYTES + 4_096))
            .map(|index| (index % 251) as u8)
            .collect();
        full[0] = 0;
        full[1] = 0xff;
        let last = full.len() - 1;
        full[last] = 0;
        std::fs::write(&path, &full).unwrap();
        let baseline = capture_path_baseline(&pet_kernel::paths::display_path(&path));
        assert_eq!(baseline.state, BaselineState::Captured);
        assert!(baseline.in_place);
        assert!(baseline.truncated);
        assert_eq!(baseline.bytes, full.len() as u64);
        assert_eq!(baseline.content.len(), super::PRE_IMAGE_MAX_BYTES);
        assert_eq!(baseline.content, &full[..super::PRE_IMAGE_MAX_BYTES]);
        assert_eq!(
            baseline.digest.as_deref(),
            Some(pet_kernel::canonical::sha256_digest(&full).as_str()),
            "digest must cover the complete first version, not just the bounded prefix"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn same_content_rewrite_is_in_place_with_the_same_digest() {
        use super::capture_path_baseline;
        use crate::runner::fish_review::BaselineState;

        let root = temp_pre_image_dir("same-content");
        let path = root.join("same.txt");
        std::fs::write(&path, "stable").unwrap();
        let first = capture_path_baseline(&pet_kernel::paths::display_path(&path));
        std::fs::write(&path, "stable").unwrap();
        let second = capture_path_baseline(&pet_kernel::paths::display_path(&path));
        assert_eq!(first.state, BaselineState::Captured);
        assert_eq!(second.state, BaselineState::Captured);
        assert!(first.in_place && second.in_place);
        assert_eq!(first.digest, second.digest);
        assert_eq!(
            first.digest,
            Some(pet_kernel::canonical::sha256_digest(b"stable"))
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn failed_write_or_later_deletion_keeps_the_captured_first_version() {
        use crate::runner::fish_review::BaselineState;

        let root = temp_pre_image_dir("failure-delete");
        let path = root.join("notes.md");
        std::fs::write(&path, "original").unwrap();
        let display = pet_kernel::paths::display_path(&path);
        let root_display = pet_kernel::paths::display_path(&root);
        let registry = pet_tools::registry(std::path::Path::new("."));
        let descriptor = registry.get("fs.write").unwrap().descriptor();
        let prepared = prepared_write_to(&display);
        let mut state = crate::runner::fish_review::ReviewState::default();
        state.capture_original_baseline(&root_display, &prepared, &descriptor);
        // A write that fails leaves the bytes unchanged; a later deletion must not erase
        // what the first write pre-image recorded either.
        let _ = std::fs::remove_file(&path);
        state.capture_original_baseline(&root_display, &prepared, &descriptor);
        let baselines = state.original_baselines();
        assert_eq!(baselines.len(), 1);
        assert_eq!(baselines[0].state, BaselineState::Captured);
        assert_eq!(baselines[0].content, b"original");

        let missing_path = root.join("never.txt");
        let missing_display = pet_kernel::paths::display_path(&missing_path);
        let missing_prepared = prepared_write_to(&missing_display);
        state.capture_original_baseline(&root_display, &missing_prepared, &descriptor);
        assert_eq!(state.original_baselines()[1].state, BaselineState::Missing);

        let directory = root.join("directory-target");
        std::fs::create_dir_all(&directory).unwrap();
        let unreadable = super::capture_path_baseline(&pet_kernel::paths::display_path(&directory));
        assert_eq!(unreadable.state, BaselineState::Unreadable);
        assert!(unreadable.in_place);
        assert!(unreadable.digest.is_none());
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The supervisor's "process was created but the program never ran" shape is not an
    /// execution observation; a command that really ran and then timed out (no exit
    /// status) still is. The distinction is `side_effect_started`, never the exit code.
    #[test]
    fn a_created_but_never_run_process_is_not_an_execution_and_a_real_timeout_still_is() {
        use super::exec_host_observation;
        use pet_kernel::event::{ErrorClass, Outcome};
        use pet_kernel::ports::{ExecShape, ToolExecution};

        let mut prepared = prepared("exec.run", None);
        prepared.arguments = serde_json::json!({"program": "python", "args": ["-c", "print(1)"]});
        prepared.exec = Some(ExecShape {
            dialect: "cmd".into(),
            program: "python".into(),
            resolved_executable: Some("C:/Python/python.exe".into()),
            opaque_constructs: Vec::new(),
            cwd: Some("C:/workspace".into()),
        });
        let created_but_never_resumed = ToolExecution {
            outcome: Outcome::Failed,
            summary: "the started process could not be resumed; nothing was left running".into(),
            output: None,
            output_digest: None,
            exit_code: None,
            error_class: Some(ErrorClass::InternalError),
            truncated: false,
            execution_quiescent: true,
            side_effect_started: false,
            details: None,
        };
        assert!(
            exec_host_observation(&prepared, &created_but_never_resumed, "C:/workspace", false)
                .is_none(),
            "a process created suspended and never resumed did not run the user program"
        );

        let ran_then_timed_out = ToolExecution {
            outcome: Outcome::CancelledQuiescent,
            summary: "timeout: the child was stopped after its deadline".into(),
            output: None,
            output_digest: None,
            exit_code: None,
            error_class: Some(ErrorClass::Timeout),
            truncated: false,
            execution_quiescent: true,
            side_effect_started: true,
            details: None,
        };
        assert!(
            exec_host_observation(&prepared, &ran_then_timed_out, "C:/workspace", false).is_some(),
            "a command that really ran and then timed out has no exit code but did execute"
        );
    }

    #[test]
    fn exec_host_observation_records_argv_cwd_exit_digest_preview_and_candidate() {
        use super::exec_host_observation;
        use pet_kernel::event::Outcome;
        use pet_kernel::ports::ExecShape;

        let envelope = serde_json::to_vec(&serde_json::json!({
            "exitCode": 0,
            "outcome": "succeeded",
            "preview": {"head": "collected 2 items\n2 passed in 0.19s", "tail": ""},
            "stdoutText": "collected 2 items\n2 passed in 0.19s\n",
            "stderrText": ""
        }))
        .unwrap();
        let mut execution = ToolExecution::succeeded("exit 0", envelope.clone());
        execution.exit_code = Some(0);
        let mut prepared = prepared("exec.run", None);
        prepared.arguments = serde_json::json!({
            "program": "python",
            "args": ["-m", "pytest", "test_calc.py"],
        });
        prepared.exec = Some(ExecShape {
            dialect: "cmd".into(),
            program: "python".into(),
            resolved_executable: Some("C:/Python/python.exe".into()),
            opaque_constructs: Vec::new(),
            cwd: Some("C:/workspace".into()),
        });
        let observation = exec_host_observation(&prepared, &execution, "C:/workspace", true)
            .expect("started exec.run is observed");
        assert_eq!(
            observation.argv,
            vec![
                "C:/Python/python.exe".to_string(),
                "-m".to_string(),
                "pytest".to_string(),
                "test_calc.py".to_string()
            ]
        );
        assert_eq!(observation.cwd.as_deref(), Some("C:/workspace"));
        assert_eq!(observation.exit_code, Some(0));
        assert_eq!(observation.outcome, "succeeded");
        assert_eq!(observation.output_digest, execution.output_digest);
        assert!(observation.output_preview.contains("2 passed in 0.19s"));
        assert!(observation.output_preview.contains("collected 2 items"));
        assert!(observation.verification_candidate);
        assert!(!observation.operation_id.is_empty());
        assert!(!observation.recorded_at.is_empty());

        let mut failed = ToolExecution::succeeded("exit 1", Vec::new());
        failed.outcome = Outcome::Failed;
        failed.exit_code = Some(1);
        let failed = exec_host_observation(&prepared, &failed, "C:/workspace", false).unwrap();
        assert_eq!(failed.outcome, "failed");
        assert_eq!(failed.exit_code, Some(1));
        assert!(!failed.verification_candidate);

        let not_started =
            ToolExecution::not_started(ErrorClass::InvalidInput, "refused before start");
        assert!(
            exec_host_observation(&prepared, &not_started, "C:/workspace", false).is_none(),
            "a call that never started is not a real execution fact"
        );
    }
}
