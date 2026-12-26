//! Generic isolated-delivery acceptance probe for `pet-harness`.
//!
//! The Python/Chromium probe script is embedded into this binary with `include_str!`,
//! so a packaged `pet-harness` needs no sidecar data file next to the executable and
//! never relies on a source-tree or developer-machine absolute path. It is written to
//! a content-addressed file in the OS temp directory at invocation time and run by a
//! Python interpreter that already has Playwright + Pillow installed; nothing is
//! installed on demand and no model is called.
//!
//! The result of [`run_delivery_probe`] is [`DeliveryProbeEvidence`], which separates
//! three things callers must not conflate:
//! - `mechanicalStatus == "fail"`: a real browser run on a fresh, tree-matching copy
//!   found mechanical failures. These may support substantive reviewer findings.
//! - `mechanicalStatus == "no_blocker_fail"`: a real browser run found no failed
//!   blocker/major checks. Quality is still `unverified`, risk-level `fail` checks
//!   and `unverified` major checks may exist, and they are surfaced in `failedChecks`,
//!   `unverifiedCheckIds`, the first entries of `checks` (prioritized for the bounded
//!   reviewer summary window), and a short factual `reason` note.
//! - `mechanicalStatus == "unverified"`: no trustworthy browser evidence exists for
//!   the current tree (missing Python/Playwright/Pillow/Chromium, launch failure,
//!   explicit/idle/outer backstop timeout, cancel, probe error, unreadable/stale
//!   result JSON, or tree/copy mismatch). A probe timeout/cancel never maps to
//!   `mechanicalStatus == "fail"`.
//!
//! Process supervision by default (both `verify-delivery` and review) does NOT kill a
//! healthy long run by a 100/150/180 s total wall deadline: `timeout_ms == 0` means no
//! fixed wall deadline, an inactivity backstop (`idle_timeout_ms`, default 90 s of zero
//! file/heartbeat/screenshot progress) catches genuinely wedged processes, and a
//! generous outer backstop (`outer_timeout_ms`, default 30 min) plus parent
//! cancellation bound runaways. Explicit `--timeout-ms N` (nonzero `timeout_ms`) is an
//! opt-in caller-chosen absolute deadline. Aborted runs keep partial screenshots on
//! disk for inspection and report them while staying `unverified`.
//!
//! CLI exit codes never use `0`: `verify-delivery` must never pass a
//! `verifySpec {mode: "command"}` check (which treats exit 0 as success) when the probe
//! itself only says `unverified`.

use std::ffi::OsStr;
use std::io::{self, Read, Seek, SeekFrom};
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

pub const PROBE_SCHEMA: &str = "delivery-probe/1";
pub const EVIDENCE_SCHEMA: &str = "delivery-probe-evidence/1";
pub const PROBE_VERSION: &str = "0.1.4";
pub const EVIDENCE_DIR_NAME: &str = ".dsh-delivery-evidence";

/// Mirrors `DEFAULT_EXCLUDES` in `resources/delivery_probe.py` and `copy_deliverable`.
pub const TREE_EXCLUDED_NAMES: [&str; 14] = [
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".dsh-attachments",
    EVIDENCE_DIR_NAME,
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".venv",
    "venv",
    ".idea",
    ".vscode",
];

pub const MECHANICAL_NO_BLOCKER_FAIL: &str = "no_blocker_fail";
pub const MECHANICAL_FAIL: &str = "fail";
pub const MECHANICAL_UNVERIFIED: &str = "unverified";
pub const MECHANICAL_NOT_APPLICABLE: &str = "not_applicable";

/// Exit codes for `pet-harness verify-delivery`. `0` is intentionally never emitted.
pub const EXIT_FAILED: i32 = 1;
pub const EXIT_UNUSABLE: i32 = 2;
pub const EXIT_UNAVAILABLE: i32 = 3;
pub const EXIT_UNVERIFIED: i32 = 4;

/// Default inactivity window: stop only when the probe produced no file, heartbeat,
/// log or screenshot progress for this long. Chosen above Python's longest single
/// Playwright operation timeout (60 s `page.goto`) so a live page is never mistaken
/// for a stalled probe merely because a stage takes 2–3 minutes.
pub const DEFAULT_PROBE_IDLE_TIMEOUT_MS: u64 = 90_000;
/// Generous last-resort runaway ceiling for the default idle-supervised mode.
pub const DEFAULT_PROBE_OUTER_TIMEOUT_MS: u64 = 1_800_000;

const SUMMARY_CHARS_LIMIT: usize = 400;
const REASON_CHARS_LIMIT: usize = 600;

const PROBE_SCRIPT: &str = include_str!("../resources/delivery_probe.py");

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn now_epoch_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn bounded_chars(text: &str, limit: usize) -> String {
    text.chars().take(limit).collect()
}

fn hex_lower(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &byte in bytes {
        out.push(HEX[(byte >> 4) as usize] as char);
        out.push(HEX[(byte & 0x0f) as usize] as char);
    }
    out
}

fn is_excluded_name(name: &OsStr) -> bool {
    let name = name.to_string_lossy();
    TREE_EXCLUDED_NAMES.iter().any(|excluded| *excluded == name)
}

pub(crate) fn is_link_or_reparse(metadata: &std::fs::Metadata) -> bool {
    if metadata.file_type().is_symlink() {
        return true;
    }
    is_reparse_point(metadata)
}

#[cfg(windows)]
fn is_reparse_point(metadata: &std::fs::Metadata) -> bool {
    use std::os::windows::fs::MetadataExt;
    const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;
    metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
}

#[cfg(not(windows))]
fn is_reparse_point(_metadata: &std::fs::Metadata) -> bool {
    false
}

fn relative_posix(path: &Path) -> String {
    path.components()
        .filter_map(|component| match component {
            Component::Normal(part) => Some(part.to_string_lossy().into_owned()),
            _ => None,
        })
        .collect::<Vec<_>>()
        .join("/")
}

fn file_sha256(path: &Path) -> io::Result<String> {
    let mut file = std::fs::File::open(path)?;
    let mut hasher = Sha256::new();
    let mut buffer = [0u8; 65_536];
    loop {
        let read = file.read(&mut buffer)?;
        if read == 0 {
            break;
        }
        hasher.update(&buffer[..read]);
    }
    Ok(hex_lower(&hasher.finalize()))
}

/// SHA-256 over `relativePosixPath + NUL + fileSha256 + LF` in ascending relative
/// path order, skipping `TREE_EXCLUDED_NAMES` and symlinks/junctions/reparse points at
/// any depth so external targets are never read or hashed. Matches
/// `delivery_probe.py:build_manifest(..., skip_defaults=True)`.
pub fn tree_sha256(root: &Path) -> io::Result<String> {
    if !root.is_dir() {
        return Err(io::Error::new(
            io::ErrorKind::NotFound,
            format!("not a directory: {}", display(root)),
        ));
    }
    let canonical_root = std::fs::canonicalize(root)?;
    let mut stack = vec![root.to_path_buf()];
    let mut files: Vec<(String, String)> = Vec::new();
    while let Some(dir) = stack.pop() {
        for entry in std::fs::read_dir(&dir)? {
            let entry = entry?;
            let file_name = entry.file_name();
            if is_excluded_name(&file_name) {
                continue;
            }
            let metadata = entry.metadata()?;
            if is_link_or_reparse(&metadata) {
                continue;
            }
            let path = entry.path();
            if metadata.is_dir() {
                let canonical_dir = std::fs::canonicalize(&path)?;
                if canonical_dir.starts_with(&canonical_root) {
                    stack.push(path);
                }
            } else if metadata.is_file() {
                let rel = relative_posix(path.strip_prefix(root).unwrap_or(&path));
                files.push((rel, file_sha256(&path)?));
            }
        }
    }
    files.sort_by(|a, b| a.0.cmp(&b.0));
    let mut hasher = Sha256::new();
    for (rel, hash) in files {
        hasher.update(rel.as_bytes());
        hasher.update(b"\0");
        hasher.update(hash.as_bytes());
        hasher.update(b"\n");
    }
    Ok(hex_lower(&hasher.finalize()))
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DeliveryProbeTarget {
    pub deliverable: PathBuf,
    pub entry: Option<String>,
}

const WEB_SOURCE_EXTS: [&str; 7] = ["html", "htm", "js", "mjs", "css", "jsx", "tsx"];

fn is_within_root(path: &Path, root: &Path) -> bool {
    let normalize = |p: &Path| {
        let text = display(p).replace('\\', "/");
        let trimmed = text.trim_end_matches('/').to_string();
        if cfg!(windows) {
            trimmed.to_ascii_lowercase()
        } else {
            trimmed
        }
    };
    let candidate = normalize(path);
    let root = normalize(root);
    candidate == root || candidate.starts_with(&format!("{root}/"))
}

fn lexical_normalize(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

fn canonical_or_self(path: &Path) -> PathBuf {
    match path.canonicalize() {
        Ok(canonical) => PathBuf::from(pet_kernel::paths::display_path(&canonical)),
        Err(_) => lexical_normalize(path),
    }
}

fn dir_depth_below(workspace: &Path, dir: &Path) -> usize {
    dir.strip_prefix(workspace)
        .map(|rel| rel.components().count())
        .unwrap_or(0)
}

fn html_document_shell(path: &Path) -> bool {
    let Ok(mut file) = std::fs::File::open(path) else {
        return false;
    };
    let mut bytes = [0u8; 16 * 1024];
    let Ok(read) = file.read(&mut bytes) else {
        return false;
    };
    let head = String::from_utf8_lossy(&bytes[..read]).to_ascii_lowercase();
    head.contains("<!doctype html") || head.contains("<html")
}

/// Finds the final web deliverable directory for an interactive HTML deliverable:
/// the nearest ancestor with `index.html` (or the changed `.html` itself when no
/// `index.html` exists). More specific deliverable directories win over a workspace
/// root `index.html`, independent of `changed_paths` order. Non-web changes and
/// excluded trees return `None`. A changed HTML fragment falls back to that nearest
/// complete entry; a full custom HTML document remains a valid entry of its own.
pub fn discover_deliverable_target(
    workspace: &Path,
    changed_paths: &[String],
) -> Option<DeliveryProbeTarget> {
    let ws_root = canonical_or_self(workspace);
    if !ws_root.is_dir() {
        return None;
    }
    let mut best: Option<(usize, bool, String, DeliveryProbeTarget)> = None;
    for raw in changed_paths {
        if raw.trim().is_empty() {
            continue;
        }
        let candidate = PathBuf::from(raw);
        let resolved = if candidate.is_absolute() {
            candidate
        } else {
            ws_root.join(candidate)
        };
        let resolved = canonical_or_self(&resolved);
        if !resolved.starts_with(&ws_root) || !is_within_root(&resolved, &ws_root) {
            continue;
        }
        let Ok(rel) = resolved.strip_prefix(&ws_root) else {
            continue;
        };
        if rel.components().any(|c| match c {
            Component::Normal(name) => is_excluded_name(name),
            _ => false,
        }) {
            continue;
        }
        let ext = resolved
            .extension()
            .map(|e| e.to_string_lossy().to_ascii_lowercase())
            .unwrap_or_default();
        if !WEB_SOURCE_EXTS.contains(&ext.as_str()) {
            continue;
        }
        let is_html = matches!(ext.as_str(), "html" | "htm");
        let start_dir = if resolved.is_dir() {
            resolved.clone()
        } else {
            resolved.parent().map(Path::to_path_buf)?
        };
        let found: Option<(PathBuf, Option<String>, bool)> = if is_html && resolved.is_file() {
            if start_dir.join("index.html").is_file() {
                Some((start_dir, None, true))
            } else if html_document_shell(&resolved) {
                Some((
                    start_dir,
                    resolved
                        .file_name()
                        .map(|name| name.to_string_lossy().into_owned()),
                    true,
                ))
            } else {
                let ancestor = start_dir
                    .ancestors()
                    .skip(1)
                    .take_while(|ancestor| ancestor.starts_with(&ws_root))
                    .find(|ancestor| ancestor.join("index.html").is_file())
                    .map(|ancestor| (ancestor.to_path_buf(), None, false));
                ancestor.or_else(|| {
                    Some((
                        start_dir,
                        resolved
                            .file_name()
                            .map(|name| name.to_string_lossy().into_owned()),
                        true,
                    ))
                })
            }
        } else {
            let mut matched = None;
            for ancestor in start_dir.ancestors() {
                if !ancestor.starts_with(&ws_root) {
                    break;
                }
                if ancestor.join("index.html").is_file() {
                    matched = Some((ancestor.to_path_buf(), None, is_html));
                    break;
                }
                if ancestor == ws_root {
                    break;
                }
            }
            matched
        };
        if let Some((dir, entry, direct_html)) = found {
            let depth = dir_depth_below(&ws_root, &dir);
            let sort_key = display(&dir);
            let better = match &best {
                None => true,
                Some((known_depth, known_html, known_key, _)) => {
                    (depth, direct_html, std::cmp::Reverse(&sort_key))
                        > (*known_depth, *known_html, std::cmp::Reverse(known_key))
                }
            };
            if better {
                best = Some((
                    depth,
                    direct_html,
                    sort_key,
                    DeliveryProbeTarget {
                        deliverable: dir,
                        entry,
                    },
                ));
            }
        }
    }
    best.map(|(_, _, _, target)| target)
}

#[derive(Clone, Debug)]
pub struct DeliveryProbeOptions {
    pub deliverable: PathBuf,
    pub out_dir: PathBuf,
    pub slug: String,
    pub entry: Option<String>,
    pub evidence_query: Option<String>,
    pub python: Option<PathBuf>,
    pub browser_executable: Option<PathBuf>,
    pub first_frame_timeout_ms: u64,
    pub phase_frames: u32,
    pub phase_gap_ms: u64,
    pub frame_window_ms: u64,
    pub interaction_limit: u32,
    /// Explicit caller-chosen absolute wall deadline in ms. `0` (default) disables a
    /// fixed total wall deadline and selects idle + outer backstop supervision.
    pub timeout_ms: u64,
    /// Maximum duration without any observed progress in idle-supervised mode.
    pub idle_timeout_ms: u64,
    /// Last-resort runaway wall ceiling in idle-supervised mode.
    pub outer_timeout_ms: u64,
    pub viewport: (u32, u32),
    pub cancel: pet_kernel::CancelToken,
    pub script_override: Option<PathBuf>,
    pub block_external: bool,
}

impl DeliveryProbeOptions {
    pub fn new(deliverable: impl Into<PathBuf>, out_dir: impl Into<PathBuf>) -> Self {
        Self {
            deliverable: deliverable.into(),
            out_dir: out_dir.into(),
            slug: "deliverable".to_string(),
            entry: None,
            evidence_query: None,
            python: None,
            browser_executable: None,
            first_frame_timeout_ms: 20_000,
            phase_frames: 3,
            phase_gap_ms: 400,
            frame_window_ms: 1_200,
            interaction_limit: 4,
            timeout_ms: 0,
            idle_timeout_ms: DEFAULT_PROBE_IDLE_TIMEOUT_MS,
            outer_timeout_ms: DEFAULT_PROBE_OUTER_TIMEOUT_MS,
            viewport: (1440, 900),
            cancel: pet_kernel::CancelToken::new(),
            script_override: None,
            block_external: false,
        }
    }

    fn rerun_command(&self, deliverable: &Path) -> Value {
        let program = std::env::current_exe()
            .map(|p| display(&p))
            .unwrap_or_else(|_| "pet-harness".to_string());
        let mut args = vec![
            "verify-delivery".to_string(),
            "--deliverable".to_string(),
            display(deliverable),
            "--out".to_string(),
            display(&self.out_dir),
            "--slug".to_string(),
            sanitize_slug(&self.slug),
        ];
        if let Some(entry) = &self.entry {
            args.push("--entry".to_string());
            args.push(entry.clone());
        }
        if let Some(query) = &self.evidence_query {
            args.push("--evidence-query".to_string());
            args.push(query.clone());
        }
        if let Some(browser) = &self.browser_executable {
            args.push("--browser-executable".to_string());
            args.push(display(browser));
        }
        if self.block_external {
            args.push("--block-external".to_string());
        }
        json!({"program": program, "args": args})
    }
}

fn sanitize_slug(raw: &str) -> String {
    let cleaned: String = raw
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || ch == '-' || ch == '_' {
                ch
            } else {
                '-'
            }
        })
        .take(64)
        .collect();
    if cleaned.trim_matches('-').is_empty() {
        "deliverable".to_string()
    } else {
        cleaned
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ProbeCheckSummary {
    pub id: String,
    pub status: String,
    pub severity: String,
    pub summary: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DeliveryProbeEvidence {
    pub schema: String,
    pub origin: String,
    pub applies: bool,
    pub mechanical_status: String,
    pub browser_evidence_available: bool,
    pub probe_verdict: String,
    pub quality_verdict: String,
    pub deliverable: String,
    pub entry_rel: Option<String>,
    pub expected_tree_sha256: Option<String>,
    pub observed_tree_sha256: Option<String>,
    pub tree_matches_current: bool,
    pub copy_verified: bool,
    pub probe_version: Option<String>,
    pub started_at_epoch_ms: Option<u64>,
    pub finished_at_epoch_ms: Option<u64>,
    pub probe_duration_ms: Option<u64>,
    pub result_json_path: Option<String>,
    pub report_path: Option<String>,
    pub screenshots_dir: Option<String>,
    pub screenshots: Vec<String>,
    pub default_screenshot: Option<String>,
    pub checks: Vec<ProbeCheckSummary>,
    pub failed_checks: Vec<ProbeCheckSummary>,
    pub blocking_failures: Vec<ProbeCheckSummary>,
    pub unverified_check_ids: Vec<String>,
    pub reason_code: Option<String>,
    pub reason: Option<String>,
    pub rerun_command: Value,
}

impl DeliveryProbeEvidence {
    pub fn not_applicable() -> Self {
        Self {
            schema: EVIDENCE_SCHEMA.to_string(),
            origin: "independent_isolated_probe".to_string(),
            applies: false,
            mechanical_status: MECHANICAL_NOT_APPLICABLE.to_string(),
            browser_evidence_available: false,
            probe_verdict: "unverified".to_string(),
            quality_verdict: "unverified".to_string(),
            deliverable: String::new(),
            entry_rel: None,
            expected_tree_sha256: None,
            observed_tree_sha256: None,
            tree_matches_current: false,
            copy_verified: false,
            probe_version: None,
            started_at_epoch_ms: None,
            finished_at_epoch_ms: None,
            probe_duration_ms: Some(0),
            result_json_path: None,
            report_path: None,
            screenshots_dir: None,
            screenshots: Vec::new(),
            default_screenshot: None,
            checks: Vec::new(),
            failed_checks: Vec::new(),
            blocking_failures: Vec::new(),
            unverified_check_ids: Vec::new(),
            reason_code: None,
            reason: None,
            rerun_command: Value::Null,
        }
    }

    pub fn unavailable(deliverable: &Path, reason_code: &str, reason: impl Into<String>) -> Self {
        let options = DeliveryProbeOptions::new(deliverable, deliverable.join(EVIDENCE_DIR_NAME));
        unavailable_evidence(
            deliverable,
            reason_code,
            reason,
            None,
            None,
            options.rerun_command(deliverable),
        )
    }
}

fn unavailable_evidence(
    deliverable: &Path,
    reason_code: &str,
    reason: impl Into<String>,
    expected_tree: Option<String>,
    result_json_path: Option<&Path>,
    rerun_command: Value,
) -> DeliveryProbeEvidence {
    DeliveryProbeEvidence {
        schema: EVIDENCE_SCHEMA.to_string(),
        origin: "independent_isolated_probe".to_string(),
        applies: true,
        mechanical_status: MECHANICAL_UNVERIFIED.to_string(),
        browser_evidence_available: false,
        probe_verdict: "unverified".to_string(),
        quality_verdict: "unverified".to_string(),
        deliverable: display(deliverable),
        entry_rel: None,
        expected_tree_sha256: expected_tree,
        observed_tree_sha256: None,
        tree_matches_current: false,
        copy_verified: false,
        probe_version: None,
        started_at_epoch_ms: None,
        finished_at_epoch_ms: None,
        probe_duration_ms: None,
        result_json_path: result_json_path.map(display),
        report_path: None,
        screenshots_dir: None,
        screenshots: Vec::new(),
        default_screenshot: None,
        checks: Vec::new(),
        failed_checks: Vec::new(),
        blocking_failures: Vec::new(),
        unverified_check_ids: Vec::new(),
        reason_code: Some(reason_code.to_string()),
        reason: Some(bounded_chars(&reason.into(), REASON_CHARS_LIMIT)),
        rerun_command,
    }
}

/// Never return exit code `0`: `mode: "command"` verification treats exit 0 as pass,
/// while even a clean mechanical probe run keeps `qualityVerdict = unverified`.
pub fn cli_exit_code(evidence: &DeliveryProbeEvidence) -> i32 {
    if evidence.reason_code.as_deref() == Some("deliverable_unusable") {
        return EXIT_UNUSABLE;
    }
    match evidence.mechanical_status.as_str() {
        MECHANICAL_FAIL => EXIT_FAILED,
        MECHANICAL_NO_BLOCKER_FAIL => EXIT_UNVERIFIED,
        _ => EXIT_UNAVAILABLE,
    }
}

pub struct ExpectedResult<'a> {
    pub deliverable: &'a Path,
    pub result_json_path: &'a Path,
    pub tree_before: Option<String>,
    pub tree_after: Option<String>,
    pub run_started_epoch_ms: u64,
}

fn same_path(a: &str, b: &Path) -> bool {
    let canonical_a = canonical_or_self(Path::new(a));
    let canonical_b = canonical_or_self(b);
    is_within_root(&canonical_a, &canonical_b) && is_within_root(&canonical_b, &canonical_a)
}

fn safe_shot_name(name: &str) -> Option<&str> {
    let path = Path::new(name);
    if path.components().count() != 1 {
        return None;
    }
    match path.extension().and_then(|ext| ext.to_str()) {
        Some(ext) if ext.eq_ignore_ascii_case("png") || ext.eq_ignore_ascii_case("jpg") => {
            path.file_name().and_then(|s| s.to_str())
        }
        _ => None,
    }
}

fn check_summary(value: &Value) -> ProbeCheckSummary {
    let status = value["status"].as_str().unwrap_or("unverified").to_string();
    ProbeCheckSummary {
        id: value["id"].as_str().unwrap_or("unknown").to_string(),
        status,
        severity: value["severity"].as_str().unwrap_or("risk").to_string(),
        summary: bounded_chars(value["summary"].as_str().unwrap_or(""), SUMMARY_CHARS_LIMIT),
    }
}

/// Downstream reviewer notes copy only the first 12 `checks` and 12
/// `unverifiedCheckIds` entries. Keep failures first, then concrete blocker/major
/// unverified facts, with `cold_start` explicitly pinned ahead of other pass checks
/// (7 blocker/major passes precede it in Python's emission order, which would otherwise
/// push it out of the 12-item window), then other major pass facts, risk context and
/// meta checks last. Stable sort preserves Python's relative order inside each band.
fn check_attention_rank(check: &ProbeCheckSummary) -> u8 {
    match check.status.as_str() {
        "fail" if check.severity == "blocker" || check.severity == "major" => 0,
        "fail" => 1,
        "unverified"
            if (check.severity == "major" || check.severity == "blocker")
                && check.id != "quality_verdict" =>
        {
            2
        }
        "pass" if check.id == "cold_start" => 3,
        "pass" if check.severity == "blocker" || check.severity == "major" => 4,
        "unverified"
            if check.severity == "risk"
                && check.id != "hud_claim_separation"
                && check.id != "evidence_state_diff" =>
        {
            5
        }
        "pass" => 6,
        _ => 7,
    }
}

/// Evaluates one `result.json` against what the caller knows independently (expected
/// deliverable, tree hash before and after the run, run start timestamp). Pure and
/// side-effect free: unit tests and `run_delivery_probe` share the exact same gate.
pub fn assess_probe_result(bytes: &[u8], expected: &ExpectedResult<'_>) -> DeliveryProbeEvidence {
    let rerun_command = json!({
        "program": std::env::current_exe().map(|p| display(&p)).unwrap_or_else(|_| "pet-harness".to_string()),
        "args": [
            "verify-delivery",
            "--deliverable", display(expected.deliverable),
            "--out", display(expected.result_json_path.parent().unwrap_or_else(|| Path::new(".")).parent().unwrap_or_else(|| Path::new("."))),
            "--slug", expected.result_json_path.parent()
                .and_then(|p| p.file_name())
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_else(|| "deliverable".to_string()),
        ]
    });
    let result_path = Some(expected.result_json_path);
    let unverified_with = |reason_code: &str,
                           reason: &str,
                           parsed: Option<&Value>,
                           observed_tree: Option<String>,
                           tree_matches: bool,
                           copy_verified: bool| {
        let mut ev = unavailable_evidence(
            expected.deliverable,
            reason_code,
            reason,
            expected
                .tree_after
                .clone()
                .or_else(|| expected.tree_before.clone()),
            result_path,
            rerun_command.clone(),
        );
        if let Some(doc) = parsed {
            ev.observed_tree_sha256 = observed_tree;
            ev.tree_matches_current = tree_matches;
            ev.copy_verified = copy_verified;
            ev.probe_version = doc["probeVersion"].as_str().map(str::to_string);
            ev.started_at_epoch_ms = doc["startedAtEpochMs"].as_u64();
            ev.finished_at_epoch_ms = doc["finishedAtEpochMs"].as_u64();
            ev.entry_rel = doc["source"]["entryRel"].as_str().map(str::to_string);
        }
        ev
    };

    let Ok(doc) = serde_json::from_slice::<Value>(bytes) else {
        return unverified_with(
            "result_unreadable",
            "result.json is not valid JSON",
            None,
            None,
            false,
            false,
        );
    };
    if doc["schema"].as_str() != Some(PROBE_SCHEMA) {
        return unverified_with(
            "result_schema_mismatch",
            "result.json schema is not delivery-probe/1",
            Some(&doc),
            None,
            false,
            false,
        );
    }
    if let Some(unavailable) = doc.get("probeUnavailable").filter(|v| !v.is_null()) {
        let reason_code = unavailable["reasonCode"]
            .as_str()
            .unwrap_or("probe_unavailable");
        let detail = unavailable["detail"]
            .as_str()
            .unwrap_or("browser probe environment unavailable");
        return unverified_with(reason_code, detail, Some(&doc), None, false, false);
    }
    if doc.get("probeError").is_some_and(|v| !v.is_null())
        || doc["probeStatus"].as_str() == Some("error")
    {
        let detail = doc["probeError"]["error"]
            .as_str()
            .unwrap_or("probe failed before completing browser checks");
        return unverified_with("probe_error", detail, Some(&doc), None, false, false);
    }

    let source_tree = doc["isolation"]["sourceManifest"]["treeSha256"]
        .as_str()
        .map(str::to_string);
    let copy_tree = doc["isolation"]["manifest"]["treeSha256"]
        .as_str()
        .map(str::to_string);
    let copy_verified = doc["isolation"]["copyVerified"].as_bool() == Some(true);

    let Some(started_ms) = doc["startedAtEpochMs"].as_u64() else {
        return unverified_with(
            "stale_result",
            "result.json lacks startedAtEpochMs proving it belongs to this run",
            Some(&doc),
            source_tree,
            false,
            copy_verified,
        );
    };
    // Same machine clock: Python records startedAtEpochMs after Rust's run start, and
    // run_delivery_probe deletes any prior result.json before spawning.
    if started_ms < expected.run_started_epoch_ms {
        return unverified_with(
            "stale_result",
            "result.json started before this run was requested (stale leftover)",
            Some(&doc),
            source_tree,
            false,
            copy_verified,
        );
    }
    let deliverable_str = doc["source"]["deliverable"].as_str().unwrap_or("");
    if deliverable_str.is_empty() || !same_path(deliverable_str, expected.deliverable) {
        return unverified_with(
            "deliverable_mismatch",
            "result.json was produced for a different deliverable directory",
            Some(&doc),
            source_tree,
            false,
            copy_verified,
        );
    }
    if !copy_verified {
        return unverified_with(
            "copy_unverified",
            "isolated copy did not match source files (copyVerified is false)",
            Some(&doc),
            source_tree,
            false,
            false,
        );
    }

    let tree_matches = match (
        &expected.tree_before,
        &expected.tree_after,
        &source_tree,
        &copy_tree,
    ) {
        (Some(before), Some(after), Some(src_hash), Some(dst_hash)) => {
            before == after && before == src_hash && src_hash == dst_hash
        }
        _ => false,
    };
    if !tree_matches {
        return unverified_with(
            "tree_fingerprint_mismatch",
            "deliverable tree hash does not match the probed copy or changed during/after the probe",
            Some(&doc),
            source_tree.clone(),
            false,
            copy_verified,
        );
    }

    let probe_verdict = doc["verdict"].as_str().unwrap_or("");
    let checks_arr = doc["checks"].as_array();
    let checks_valid = checks_arr.map(|list| !list.is_empty()).unwrap_or(false);
    if !checks_valid
        || doc["probeStatus"].as_str() != Some("completed")
        || !matches!(probe_verdict, "fail" | "unverified")
    {
        return unverified_with(
            "result_incomplete",
            "result.json is missing completed checks or a valid verdict",
            Some(&doc),
            source_tree,
            false,
            copy_verified,
        );
    }

    let mut checks: Vec<ProbeCheckSummary> = checks_arr
        .map(|list| list.iter().map(check_summary).collect())
        .unwrap_or_default();
    checks.sort_by_key(check_attention_rank);
    let failed_checks: Vec<ProbeCheckSummary> = checks
        .iter()
        .filter(|c| c.status == "fail")
        .cloned()
        .collect();
    let blocking_failures: Vec<ProbeCheckSummary> = failed_checks
        .iter()
        .filter(|c| c.severity == "blocker" || c.severity == "major")
        .cloned()
        .collect();
    if probe_verdict == "unverified" && !blocking_failures.is_empty() {
        return unverified_with(
            "result_inconsistent",
            "probe verdict is unverified while blocker/major checks failed",
            Some(&doc),
            source_tree,
            false,
            copy_verified,
        );
    }
    let unverified_check_ids: Vec<String> = checks
        .iter()
        .filter(|c| c.status != "pass" && c.status != "fail")
        .map(|c| c.id.clone())
        .collect();

    let out_dir = expected
        .result_json_path
        .parent()
        .map(Path::to_path_buf)
        .unwrap_or_else(|| PathBuf::from("."));
    let screenshots_dir_path = out_dir.join("screenshots");
    let screenshots_dir = screenshots_dir_path
        .is_dir()
        .then(|| display(&screenshots_dir_path));
    let mut screenshots = Vec::new();
    let mut default_screenshot = None;
    if let Some(name) = doc["defaultState"]["screenshot"]
        .as_str()
        .and_then(safe_shot_name)
    {
        let full = screenshots_dir_path.join(name);
        if full.is_file() {
            let path_text = display(&full);
            default_screenshot = Some(path_text.clone());
            screenshots.push(path_text);
        }
    }
    if let Some(phases) = doc["phases"].as_array() {
        for phase in phases {
            if let Some(frames) = phase["frames"].as_array() {
                for frame in frames.iter().filter_map(Value::as_str) {
                    if let Some(name) = safe_shot_name(frame) {
                        let full = screenshots_dir_path.join(name);
                        if full.is_file() {
                            screenshots.push(display(&full));
                        }
                    }
                }
            }
        }
    }
    screenshots.sort();
    screenshots.dedup();
    let report_file = out_dir.join("report.md");
    let report_path = report_file.is_file().then(|| display(&report_file));

    let reason = if probe_verdict == "fail" {
        None
    } else {
        let risk_fails: Vec<&ProbeCheckSummary> = failed_checks
            .iter()
            .filter(|c| c.severity != "blocker" && c.severity != "major")
            .collect();
        let major_unverified: Vec<&ProbeCheckSummary> = checks
            .iter()
            .filter(|c| {
                c.status == "unverified"
                    && (c.severity == "major" || c.severity == "blocker")
                    && c.id != "quality_verdict"
            })
            .collect();
        let risk_names: Vec<&str> = risk_fails.iter().take(2).map(|c| c.id.as_str()).collect();
        let unverified_names: Vec<&str> = major_unverified
            .iter()
            .take(2)
            .map(|c| c.id.as_str())
            .collect();
        Some(bounded_chars(
            &format!(
                "no blocker/major fail (quality unverified); riskFail[{}]={}; majorUnverified[{}]={}",
                risk_fails.len(),
                risk_names.join(","),
                major_unverified.len(),
                unverified_names.join(",")
            ),
            196,
        ))
    };

    DeliveryProbeEvidence {
        schema: EVIDENCE_SCHEMA.to_string(),
        origin: "independent_isolated_probe".to_string(),
        applies: true,
        mechanical_status: if probe_verdict == "fail" {
            MECHANICAL_FAIL.to_string()
        } else {
            MECHANICAL_NO_BLOCKER_FAIL.to_string()
        },
        browser_evidence_available: true,
        probe_verdict: probe_verdict.to_string(),
        quality_verdict: "unverified".to_string(),
        deliverable: display(expected.deliverable),
        entry_rel: doc["source"]["entryRel"].as_str().map(str::to_string),
        expected_tree_sha256: expected.tree_before.clone(),
        observed_tree_sha256: source_tree,
        tree_matches_current: true,
        copy_verified: true,
        probe_version: doc["probeVersion"].as_str().map(str::to_string),
        started_at_epoch_ms: Some(started_ms),
        finished_at_epoch_ms: doc["finishedAtEpochMs"].as_u64(),
        probe_duration_ms: None,
        result_json_path: Some(display(expected.result_json_path)),
        report_path,
        screenshots_dir,
        screenshots,
        default_screenshot,
        checks,
        failed_checks,
        blocking_failures,
        unverified_check_ids,
        reason_code: None,
        reason,
        rerun_command,
    }
}

fn random_hex_suffix() -> String {
    let mut bytes = [0u8; 8];
    if getrandom::getrandom(&mut bytes).is_ok() {
        hex_lower(&bytes)
    } else {
        format!("{:x}", now_epoch_ms())
    }
}

fn create_private_dir(dir: &Path) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new().mode(0o700).create(dir)?;
        // Explicit chmod so an existing path or umask cannot leave group/world bits.
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700))?;
        Ok(())
    }
    #[cfg(not(unix))]
    {
        std::fs::create_dir_all(dir)
    }
}

/// Per-run private directory (0700 on Unix) holding only `delivery_probe.py`. Python
/// puts the script's directory on `sys.path[0]`, so no other user can plant a
/// `sitecustomize.py` next to a shared predictable script path. Removed on Drop.
struct PrivateScriptDir {
    dir: PathBuf,
    path: PathBuf,
}

impl PrivateScriptDir {
    fn materialize() -> io::Result<Self> {
        let dir = std::env::temp_dir().join(format!(
            "dsh-delivery-probe-script-{}-{}",
            std::process::id(),
            random_hex_suffix()
        ));
        create_private_dir(&dir)?;
        let path = dir.join("delivery_probe.py");
        if let Err(error) = std::fs::write(&path, PROBE_SCRIPT.as_bytes()) {
            let _ = std::fs::remove_dir_all(&dir);
            return Err(error);
        }
        Ok(Self { dir, path })
    }
}

impl Drop for PrivateScriptDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

/// Windows kernel Job Object with `KILL_ON_JOB_CLOSE`: every process spawned while
/// the child runs belongs to this job and dies when it is terminated or the handle
/// closes, independent of parent-PID tree links. Spawn uses `CREATE_SUSPENDED` and
/// resumes only after assignment (same pattern as `pet-tools::process_tree`).
#[cfg(windows)]
mod win_job {
    use std::io;

    pub use windows_sys::Win32::System::Threading::{CREATE_NO_WINDOW, CREATE_SUSPENDED};
    use windows_sys::Win32::{
        Foundation::{CloseHandle, HANDLE},
        System::{
            Diagnostics::ToolHelp::{
                CreateToolhelp32Snapshot, Thread32First, Thread32Next, TH32CS_SNAPTHREAD,
                THREADENTRY32,
            },
            JobObjects::{
                AssignProcessToJobObject, CreateJobObjectW, JobObjectBasicAccountingInformation,
                JobObjectExtendedLimitInformation, QueryInformationJobObject,
                SetInformationJobObject, TerminateJobObject,
                JOBOBJECT_BASIC_ACCOUNTING_INFORMATION, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
                JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
            },
            Threading::{OpenThread, ResumeThread, THREAD_SUSPEND_RESUME},
        },
    };

    pub struct Job(HANDLE);

    unsafe impl Send for Job {}
    unsafe impl Sync for Job {}

    impl Job {
        pub fn new() -> io::Result<Self> {
            let handle = unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) };
            if handle.is_null() {
                return Err(io::Error::last_os_error());
            }
            let job = Self(handle);
            let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = unsafe {
                SetInformationJobObject(
                    job.0,
                    JobObjectExtendedLimitInformation,
                    &info as *const _ as *const _,
                    std::mem::size_of_val(&info) as u32,
                )
            };
            if ok == 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(job)
            }
        }

        pub fn assign(&self, process: HANDLE) -> io::Result<()> {
            if unsafe { AssignProcessToJobObject(self.0, process) } == 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(())
            }
        }

        pub fn terminate(&self) -> io::Result<()> {
            if unsafe { TerminateJobObject(self.0, 1) } == 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(())
            }
        }

        pub fn active_processes(&self) -> io::Result<u32> {
            let mut info = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION::default();
            let ok = unsafe {
                QueryInformationJobObject(
                    self.0,
                    JobObjectBasicAccountingInformation,
                    &mut info as *mut _ as *mut _,
                    std::mem::size_of_val(&info) as u32,
                    std::ptr::null_mut(),
                )
            };
            if ok == 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(info.ActiveProcesses)
            }
        }
    }

    impl Drop for Job {
        fn drop(&mut self) {
            unsafe { CloseHandle(self.0) };
        }
    }

    pub fn resume_process(process: HANDLE, pid: u32) -> io::Result<()> {
        if let Some(ok) = resume_via_ntdll(process) {
            return if ok {
                Ok(())
            } else {
                Err(io::Error::last_os_error())
            };
        }
        resume_by_enumeration(pid)
    }

    fn resume_via_ntdll(process: HANDLE) -> Option<bool> {
        use windows_sys::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress};
        let ntdll: Vec<u16> = "ntdll.dll\0".encode_utf16().collect();
        unsafe {
            let module = GetModuleHandleW(ntdll.as_ptr());
            if module.is_null() {
                return None;
            }
            let symbol = GetProcAddress(module, c"NtResumeProcess".as_ptr().cast())?;
            let resume: unsafe extern "system" fn(HANDLE) -> i32 = std::mem::transmute(symbol);
            Some(resume(process) >= 0)
        }
    }

    fn resume_by_enumeration(pid: u32) -> io::Result<()> {
        unsafe {
            let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
            if snapshot.is_null() {
                return Err(io::Error::last_os_error());
            }
            let mut entry: THREADENTRY32 = std::mem::zeroed();
            entry.dwSize = std::mem::size_of::<THREADENTRY32>() as u32;
            let mut resumed = false;
            let mut more = Thread32First(snapshot, &mut entry) != 0;
            while more {
                if entry.th32OwnerProcessID == pid {
                    let thread = OpenThread(THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID);
                    if !thread.is_null() {
                        resumed |= ResumeThread(thread) != u32::MAX;
                        CloseHandle(thread);
                    }
                    if resumed {
                        break;
                    }
                }
                more = Thread32Next(snapshot, &mut entry) != 0;
            }
            CloseHandle(snapshot);
            if resumed {
                Ok(())
            } else {
                Err(io::Error::other(
                    "no thread of the probe process could be resumed",
                ))
            }
        }
    }
}

struct ProbeTree {
    #[cfg(windows)]
    job: Option<win_job::Job>,
    #[cfg(unix)]
    pgid: u32,
}

struct TreeStopReport {
    reaped: bool,
    tree_gone_proven: bool,
    detail: String,
}

impl ProbeTree {
    fn cleanup_survivors(&self) {
        #[cfg(windows)]
        if let Some(job) = &self.job {
            let _ = job.terminate();
        }
    }
}

#[cfg(windows)]
impl ProbeTree {
    fn kill_and_reap(&mut self, process: &mut std::process::Child) -> TreeStopReport {
        {
            let job_requested = self.job.as_ref().map(|job| job.terminate().is_ok());
            let taskkill_ok = run_bounded_quiet(
                &mut {
                    let pid = process.id().to_string();
                    let mut cmd = Command::new("taskkill");
                    cmd.args(["/PID", &pid, "/T", "/F"]);
                    cmd
                },
                2_000,
            );
            let reaped = reap_child_bounded(process, Duration::from_secs(5));
            let mut active = self
                .job
                .as_ref()
                .and_then(|job| job.active_processes().ok());
            let grace_end = Instant::now() + Duration::from_secs(2);
            while active != Some(0) && Instant::now() < grace_end {
                std::thread::sleep(Duration::from_millis(30));
                active = self
                    .job
                    .as_ref()
                    .and_then(|job| job.active_processes().ok());
            }
            let tree_gone_proven = reaped && active == Some(0);
            TreeStopReport {
                reaped,
                tree_gone_proven,
                detail: format!(
                    "job terminate requested={job_requested:?}, taskkill exited={taskkill_ok}, child reaped={reaped}, job active processes={active:?}"
                ),
            }
        }
    }
}

#[cfg(unix)]
impl ProbeTree {
    fn kill_and_reap(&mut self, process: &mut std::process::Child) -> TreeStopReport {
        {
            let pgid = format!("-{}", self.pgid);
            let _ = run_bounded_quiet(
                &mut Command::new("kill").args(["-TERM", "--", pgid.as_str()]),
                2_000,
            );
            let early = reap_child_bounded(process, Duration::from_millis(1_500));
            let _ = run_bounded_quiet(
                &mut Command::new("kill").args(["-KILL", "--", pgid.as_str()]),
                2_000,
            );
            let _ = process.kill();
            let reaped = early || reap_child_bounded(process, Duration::from_secs(3));
            let mut group_gone = !process_group_exists(self.pgid);
            let grace_end = Instant::now() + Duration::from_millis(1_500);
            while !group_gone && Instant::now() < grace_end {
                std::thread::sleep(Duration::from_millis(40));
                group_gone = !process_group_exists(self.pgid);
            }
            TreeStopReport {
                reaped,
                tree_gone_proven: reaped && group_gone,
                detail: format!(
                    "process group -{} signalled TERM/KILL, child reaped={reaped}, group gone={group_gone}",
                    self.pgid
                ),
            }
        }
    }
}

impl Drop for ProbeTree {
    fn drop(&mut self) {
        #[cfg(windows)]
        self.cleanup_survivors();
    }
}

#[cfg(unix)]
fn process_group_exists(pgid: u32) -> bool {
    let target = format!("-{pgid}");
    run_bounded_quiet(
        &mut Command::new("kill").args(["-0", "--", target.as_str()]),
        2_000,
    )
}

fn reap_child_bounded(process: &mut std::process::Child, budget: Duration) -> bool {
    let deadline = Instant::now() + budget;
    loop {
        match process.try_wait() {
            Ok(Some(_)) => return true,
            Ok(None) => {}
            Err(_) => {}
        }
        if Instant::now() >= deadline {
            break;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    let _ = process.kill();
    let kill_deadline = Instant::now() + Duration::from_secs(2);
    loop {
        if let Ok(Some(_)) = process.try_wait() {
            return true;
        }
        if Instant::now() >= kill_deadline {
            return false;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

fn run_bounded_quiet(command: &mut Command, timeout_ms: u64) -> bool {
    command
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(win_job::CREATE_NO_WINDOW);
    }
    let Ok(mut child) = command.spawn() else {
        return false;
    };
    let deadline = Instant::now() + Duration::from_millis(timeout_ms.max(100));
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return status.success(),
            Ok(None) => {}
            Err(_) => return false,
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            let _ = reap_child_bounded(&mut child, Duration::from_secs(1));
            return false;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

fn read_log_tail(path: &Path, max_bytes: u64) -> String {
    let Ok(mut file) = std::fs::File::open(path) else {
        return String::new();
    };
    let len = file.metadata().map(|meta| meta.len()).unwrap_or(0);
    if file
        .seek(SeekFrom::Start(len.saturating_sub(max_bytes)))
        .is_err()
    {
        return String::new();
    }
    let mut buf = Vec::with_capacity(max_bytes.min(65_536) as usize);
    if file.take(max_bytes).read_to_end(&mut buf).is_err() {
        return String::new();
    }
    String::from_utf8_lossy(&buf).into_owned()
}

fn scrubbed_command(
    program: &Path,
    args: &[String],
    cwd: &Path,
    stdout_file: std::fs::File,
    stderr_file: std::fs::File,
) -> Command {
    let mut command = Command::new(program);
    command
        .args(args)
        .current_dir(cwd)
        .stdin(Stdio::null())
        // Regular files, never pipes: a grandchild holding inherited stdout/stderr
        // can never block a reader thread or keep run_delivery_probe from returning.
        .stdout(Stdio::from(stdout_file))
        .stderr(Stdio::from(stderr_file))
        .env_clear();
    for (name, value) in std::env::vars_os() {
        let name_text = name.to_string_lossy();
        if name_text.is_empty()
            || name_text.contains('=')
            || pet_kernel::exec_env::is_credential_shaped(&name_text)
        {
            continue;
        }
        command.env(name, value);
    }
    command.env("PYTHONIOENCODING", "utf-8");
    command.env("PYTHONUTF8", "1");
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(win_job::CREATE_SUSPENDED | win_job::CREATE_NO_WINDOW);
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    command
}

fn spawn_probe_process(command: &mut Command) -> io::Result<(std::process::Child, ProbeTree)> {
    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawHandle;
        let mut job = win_job::Job::new().ok();
        let mut child = command.spawn()?;
        let raw = child.as_raw_handle() as windows_sys::Win32::Foundation::HANDLE;
        if job.as_ref().is_some_and(|j| j.assign(raw).is_err()) {
            job = None;
        }
        if win_job::resume_process(raw, child.id()).is_err() {
            if let Some(j) = &job {
                let _ = j.terminate();
            }
            let _ = child.kill();
            let _ = reap_child_bounded(&mut child, Duration::from_secs(3));
            return Err(io::Error::other(
                "probe child could not be resumed after spawn",
            ));
        }
        Ok((child, ProbeTree { job }))
    }
    #[cfg(unix)]
    {
        // process_group(0) made the child a group leader (PGID == child PID).
        let child = command.spawn()?;
        let pgid = child.id();
        Ok((child, ProbeTree { pgid }))
    }
    #[cfg(not(any(windows, unix)))]
    {
        let child = command.spawn()?;
        Ok((child, ProbeTree {}))
    }
}

fn python_candidates(options: &DeliveryProbeOptions) -> Vec<PathBuf> {
    if let Some(explicit) = &options.python {
        return vec![explicit.clone()];
    }
    let mut out = Vec::new();
    if let Some(env_python) = std::env::var_os("PET_PYTHON") {
        if !env_python.is_empty() {
            out.push(PathBuf::from(env_python));
        }
    }
    out.push(PathBuf::from("python"));
    out.push(PathBuf::from("python3"));
    out
}

/// Which supervision backstop stopped a running probe. Mirrors
/// `pet-tools` `ExecTimePolicy`: an explicit caller deadline is distinct from an
/// inactivity stop, so timeout summaries say which one fired.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProbeStopReason {
    HardTimeout,
    IdleTimeout,
    OuterTimeout,
}

/// Inactivity/runaway decision for the probe supervisor. Time and progress facts are
/// fed in by the caller, so tests drive arbitrarily long timelines (e.g. >180 s of
/// continuous progress) deterministically without sleeping.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ProbeWatchdog {
    hard_timeout_ms: u64,
    idle_timeout_ms: u64,
    outer_timeout_ms: u64,
    started_ms: u64,
    last_progress_ms: u64,
}

impl ProbeWatchdog {
    pub fn new(options: &DeliveryProbeOptions, now_ms: u64) -> Self {
        if options.timeout_ms > 0 {
            Self::with_limits(options.timeout_ms, 0, 0, now_ms)
        } else {
            Self::with_limits(0, options.idle_timeout_ms, options.outer_timeout_ms, now_ms)
        }
    }

    pub fn with_limits(
        hard_timeout_ms: u64,
        idle_timeout_ms: u64,
        outer_timeout_ms: u64,
        now_ms: u64,
    ) -> Self {
        Self {
            hard_timeout_ms,
            idle_timeout_ms,
            outer_timeout_ms,
            started_ms: now_ms,
            last_progress_ms: now_ms,
        }
    }

    pub fn observe(&mut self, now_ms: u64, progressed: bool) -> Option<ProbeStopReason> {
        if progressed {
            self.last_progress_ms = now_ms;
        }
        if self.hard_timeout_ms > 0
            && now_ms.saturating_sub(self.started_ms) >= self.hard_timeout_ms
        {
            return Some(ProbeStopReason::HardTimeout);
        }
        if self.idle_timeout_ms > 0
            && now_ms.saturating_sub(self.last_progress_ms) >= self.idle_timeout_ms
        {
            return Some(ProbeStopReason::IdleTimeout);
        }
        if self.outer_timeout_ms > 0
            && now_ms.saturating_sub(self.started_ms) >= self.outer_timeout_ms
        {
            return Some(ProbeStopReason::OuterTimeout);
        }
        None
    }
}

/// Lightweight metadata-only view of probe outputs in `case_dir` and its
/// `screenshots/` directory (does not read file contents, does not follow links or
/// recurse into deliverable copies).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ProbeActivitySample {
    pub bytes: u64,
    pub files: u64,
    pub latest_mtime_ms: u64,
}

pub fn probe_activity_sample(case_dir: &Path) -> ProbeActivitySample {
    let mut sample = ProbeActivitySample::default();
    for dir in [case_dir.to_path_buf(), case_dir.join("screenshots")] {
        let Ok(entries) = std::fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.filter_map(Result::ok) {
            if !entry.file_type().map(|t| t.is_file()).unwrap_or(false) {
                continue;
            }
            if let Ok(meta) = entry.metadata() {
                sample.bytes = sample.bytes.saturating_add(meta.len());
                sample.files = sample.files.saturating_add(1);
                if let Ok(mtime) = meta.modified().and_then(|t| {
                    t.duration_since(UNIX_EPOCH)
                        .map_err(|_| std::io::Error::other("mtime before epoch"))
                }) {
                    sample.latest_mtime_ms = sample
                        .latest_mtime_ms
                        .max(mtime.as_millis().min(u64::MAX as u128) as u64);
                }
            }
        }
    }
    sample
}

fn collect_partial_screenshots(case_dir: &Path) -> (Option<String>, Option<String>, Vec<String>) {
    let shots_dir = case_dir.join("screenshots");
    let mut screenshots = Vec::new();
    if let Ok(entries) = std::fs::read_dir(&shots_dir) {
        for entry in entries.filter_map(Result::ok) {
            if !entry.file_type().map(|t| t.is_file()).unwrap_or(false) {
                continue;
            }
            let path = entry.path();
            let ext = path
                .extension()
                .map(|e| e.to_string_lossy().to_ascii_lowercase())
                .unwrap_or_default();
            if matches!(ext.as_str(), "png" | "jpg" | "jpeg") {
                screenshots.push(display(&path));
            }
        }
    }
    screenshots.sort();
    screenshots.dedup();
    let shots_dir_field = shots_dir.is_dir().then(|| display(&shots_dir));
    let default_shot = shots_dir.join("00-default.png");
    let default_field = default_shot.is_file().then(|| display(&default_shot));
    (shots_dir_field, default_field, screenshots)
}

/// Runs the embedded probe against `options.deliverable` and validates its result.
/// Never returns fake pass evidence: any environment, process, freshness or tree
/// problem yields `mechanicalStatus = "unverified"` with a `reasonCode`.
pub fn run_delivery_probe(options: &DeliveryProbeOptions) -> DeliveryProbeEvidence {
    let started_instant = Instant::now();
    let deliverable = canonical_or_self(&options.deliverable);
    let slug = sanitize_slug(&options.slug);
    let rerun_command = options.rerun_command(&deliverable);
    if !deliverable.is_dir() {
        let mut ev = unavailable_evidence(
            &deliverable,
            "deliverable_unusable",
            format!(
                "deliverable directory does not exist: {}",
                display(&deliverable)
            ),
            None,
            None,
            rerun_command,
        );
        ev.probe_duration_ms = Some(started_instant.elapsed().as_millis() as u64);
        return ev;
    }

    let case_dir = options.out_dir.join(&slug);
    let result_json_path = case_dir.join("result.json");
    if let Err(error) = std::fs::create_dir_all(&case_dir) {
        let mut ev = unavailable_evidence(
            &deliverable,
            "evidence_dir_unwritable",
            format!(
                "cannot create probe output dir {}: {error}",
                display(&case_dir)
            ),
            None,
            None,
            rerun_command,
        );
        ev.probe_duration_ms = Some(started_instant.elapsed().as_millis() as u64);
        return ev;
    }
    // Remove any prior run's result/progress before starting so a crash or failed spawn
    // can never leave a stale result.json or prior heartbeat as fresh evidence.
    let _ = std::fs::remove_file(&result_json_path);
    let _ = std::fs::remove_file(case_dir.join("_probe_progress.jsonl"));

    let tree_before = match tree_sha256(&deliverable) {
        Ok(hash) => hash,
        Err(error) => {
            let mut ev = unavailable_evidence(
                &deliverable,
                "tree_unreadable",
                format!("cannot fingerprint deliverable tree: {error}"),
                None,
                Some(&result_json_path),
                rerun_command,
            );
            ev.probe_duration_ms = Some(started_instant.elapsed().as_millis() as u64);
            return ev;
        }
    };

    let (script_path, _private_script) = match options.script_override.as_ref() {
        Some(path) => (path.clone(), None),
        None => match PrivateScriptDir::materialize() {
            Ok(private) => (private.path.clone(), Some(private)),
            Err(error) => {
                let mut ev = unavailable_evidence(
                    &deliverable,
                    "probe_script_unwritable",
                    format!("cannot materialize embedded probe script: {error}"),
                    Some(tree_before),
                    Some(&result_json_path),
                    rerun_command,
                );
                ev.probe_duration_ms = Some(started_instant.elapsed().as_millis() as u64);
                return ev;
            }
        },
    };

    let mut args: Vec<String> = vec![
        "-u".to_string(),
        display(&script_path),
        "--deliverable".to_string(),
        display(&deliverable),
        "--slug".to_string(),
        slug.clone(),
        "--out".to_string(),
        display(&options.out_dir),
        "--viewport".to_string(),
        format!("{}x{}", options.viewport.0, options.viewport.1),
        "--first-frame-timeout-ms".to_string(),
        options.first_frame_timeout_ms.to_string(),
        "--phase-frames".to_string(),
        options.phase_frames.to_string(),
        "--phase-gap-ms".to_string(),
        options.phase_gap_ms.to_string(),
        "--interaction-limit".to_string(),
        options.interaction_limit.to_string(),
        "--frame-window-ms".to_string(),
        options.frame_window_ms.to_string(),
    ];
    if let Some(entry) = &options.entry {
        args.push("--entry".to_string());
        args.push(entry.clone());
    }
    if let Some(query) = &options.evidence_query {
        args.push("--evidence-query".to_string());
        args.push(query.clone());
    }
    if let Some(browser) = &options.browser_executable {
        args.push("--browser-executable".to_string());
        args.push(display(browser));
    }
    if options.block_external {
        args.push("--block-external".to_string());
    }

    if options.cancel.is_cancelled() {
        let mut ev = unavailable_evidence(
            &deliverable,
            "cancelled",
            "delivery probe cancelled before the interpreter started",
            Some(tree_before),
            None,
            rerun_command,
        );
        ev.probe_duration_ms = Some(started_instant.elapsed().as_millis() as u64);
        return ev;
    }

    let stdout_log = case_dir.join("_runner_stdout.log");
    let stderr_log = case_dir.join("_runner_stderr.log");
    let run_started_epoch_ms = now_epoch_ms();
    let mut child_and_tree: Option<(std::process::Child, ProbeTree)> = None;
    let mut spawn_errors: Vec<String> = Vec::new();
    let mut launch_failed_after_spawn = false;
    for candidate in python_candidates(options) {
        let out_file = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .open(&stdout_log);
        let err_file = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .open(&stderr_log);
        let (Ok(out_file), Ok(err_file)) = (out_file, err_file) else {
            spawn_errors.push(format!(
                "{}: cannot open runner log files",
                display(&candidate)
            ));
            continue;
        };
        let mut command = scrubbed_command(&candidate, &args, &deliverable, out_file, err_file);
        match spawn_probe_process(&mut command) {
            Ok(spawned) => {
                child_and_tree = Some(spawned);
                break;
            }
            Err(error) => {
                if error.to_string().contains("could not be resumed") {
                    launch_failed_after_spawn = true;
                }
                spawn_errors.push(format!("{}: {error}", display(&candidate)));
            }
        }
    }
    let Some((mut process, mut tree)) = child_and_tree else {
        let _ = std::fs::remove_file(&stdout_log);
        let _ = std::fs::remove_file(&stderr_log);
        let reason_code = if launch_failed_after_spawn {
            "process_start_failed"
        } else {
            "python_missing"
        };
        let mut ev = unavailable_evidence(
            &deliverable,
            reason_code,
            format!(
                "no Python interpreter could be started and supervised ({})",
                spawn_errors.join("; ")
            ),
            Some(tree_before),
            Some(&result_json_path),
            rerun_command,
        );
        ev.probe_duration_ms = Some(started_instant.elapsed().as_millis() as u64);
        return ev;
    };
    let loop_t0 = Instant::now();
    let mut watchdog = ProbeWatchdog::new(options, 0);
    let mut last_activity = probe_activity_sample(&case_dir);
    let mut last_activity_poll = Instant::now();
    let mut status: Option<std::process::ExitStatus> = None;
    let mut abort_code: Option<&'static str> = None;
    let mut abort_detail = String::new();
    loop {
        if options.cancel.is_cancelled() {
            let report = tree.kill_and_reap(&mut process);
            abort_code = Some("cancelled");
            abort_detail = format!(
                "probe cancelled (parent/user cancel); process tree stopped (child reaped={}, tree termination proven={})",
                report.reaped, report.tree_gone_proven
            );
            break;
        }
        match process.try_wait() {
            Ok(Some(exit)) => {
                status = Some(exit);
                tree.cleanup_survivors();
                break;
            }
            Ok(None) => {}
            Err(error) => {
                let report = tree.kill_and_reap(&mut process);
                abort_code = Some("probe_error");
                abort_detail = format!("process try_wait failed: {error} ({})", report.detail);
                break;
            }
        }
        let progressed = if last_activity_poll.elapsed() >= Duration::from_millis(200) {
            last_activity_poll = Instant::now();
            let sample = probe_activity_sample(&case_dir);
            let changed = sample != last_activity;
            if changed {
                last_activity = sample;
            }
            changed
        } else {
            false
        };
        let now_ms = loop_t0.elapsed().as_millis() as u64;
        if let Some(stop) = watchdog.observe(now_ms, progressed) {
            let report = tree.kill_and_reap(&mut process);
            let (code, summary) = match stop {
                ProbeStopReason::HardTimeout => (
                    "probe_timeout",
                    format!(
                        "delivery probe exceeded caller's explicit absolute timeout of {} ms",
                        options.timeout_ms
                    ),
                ),
                ProbeStopReason::IdleTimeout => (
                    "probe_idle_timeout",
                    format!(
                        "delivery probe made no file/screenshot/log progress for the {} ms idle window (still running at total {} ms)",
                        options.idle_timeout_ms, now_ms
                    ),
                ),
                ProbeStopReason::OuterTimeout => (
                    "probe_outer_timeout",
                    format!(
                        "delivery probe exceeded the generous {} ms outer backstop",
                        options.outer_timeout_ms
                    ),
                ),
            };
            abort_code = Some(code);
            abort_detail = format!(
                "{summary} (child reaped={}, tree termination proven={}, {})",
                report.reaped, report.tree_gone_proven, report.detail
            );
            break;
        }
        std::thread::sleep(Duration::from_millis(25));
    }
    drop(tree);

    let stdout_tail = read_log_tail(&stdout_log, 65_536);
    let stderr_tail = read_log_tail(&stderr_log, 65_536);
    let _ = std::fs::remove_file(&stdout_log);
    let _ = std::fs::remove_file(&stderr_log);

    if let Some(reason_code) = abort_code {
        // Preserve partial browser artifacts produced before cancel/idle/outer stop.
        // The run is aborted so evidence is honestly unverified, never mechanical fail.
        let (screenshots_dir, default_screenshot, screenshots) =
            collect_partial_screenshots(&case_dir);
        let preserved_count = screenshots.len();
        let mut ev = unavailable_evidence(
            &deliverable,
            reason_code,
            format!(
                "{abort_detail}; run incomplete so evidence is unverified (not a mechanical fail); {preserved_count} partial screenshot(s) preserved on disk; stderr tail: {}",
                bounded_chars(&stderr_tail, 180)
            ),
            Some(tree_before),
            result_json_path.is_file().then_some(result_json_path.as_path()),
            rerun_command,
        );
        ev.screenshots_dir = screenshots_dir;
        ev.default_screenshot = default_screenshot;
        ev.screenshots = screenshots;
        ev.probe_duration_ms = Some(started_instant.elapsed().as_millis() as u64);
        return ev;
    }

    let tree_after = tree_sha256(&deliverable).ok();
    let mut evidence = match std::fs::read(&result_json_path) {
        Ok(bytes) => {
            let expected = ExpectedResult {
                deliverable: &deliverable,
                result_json_path: &result_json_path,
                tree_before: Some(tree_before),
                tree_after,
                run_started_epoch_ms,
            };
            assess_probe_result(&bytes, &expected)
        }
        Err(error) => unavailable_evidence(
            &deliverable,
            "result_missing",
            format!(
                "probe process exited with {:?} without writing result.json ({error}); stderr tail: {}",
                status.and_then(|s| s.code()),
                bounded_chars(&stderr_tail, 300)
            ),
            Some(tree_before),
            Some(&result_json_path),
            rerun_command.clone(),
        ),
    };
    evidence.probe_duration_ms = Some(started_instant.elapsed().as_millis() as u64);
    evidence.rerun_command = rerun_command;
    if evidence.reason.is_none() && evidence.mechanical_status == MECHANICAL_UNVERIFIED {
        let code = status.and_then(|s| s.code()).unwrap_or(-1);
        evidence.reason = Some(bounded_chars(
            &format!(
                "probe exit code {code}; stdout tail: {}",
                bounded_chars(&stdout_tail, 300)
            ),
            REASON_CHARS_LIMIT,
        ));
    }
    evidence
}
