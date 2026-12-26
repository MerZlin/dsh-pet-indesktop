//! What one process tells another about this turn's artifacts.
//!
//! `verifySpec {mode: "artifacts"}` has no command: the submission declares *how* the
//! turn's result is checked, not *what program* decides it, because a model that writes
//! its own exit-0 criterion has verified nothing. The harness therefore records, in the
//! turn that produced them, the final path of every successful write and the digest it
//! read back immediately afterwards (see `pet_loop::TurnSession`), writes those
//! expectations into an [`ArtifactManifest`], and hands them to an independent child
//! process — `pet-harness verify-artifacts` — which recomputes every digest from its own
//! read and returns an [`ArtifactReport`].
//!
//! A program has no path to record, so an execution attributes its output by comparison
//! instead: `exec.run` scans the workspace before and after the child and reports the
//! difference ([`WorkspaceChanges`]), which the loop adopts into the same ledger under the
//! same rule — the digest a check stands on is the harness's own read, never the writer's
//! claim.
//!
//! The types live here, in the crate every side already depends on, so the writer
//! and the reader cannot drift: a field added on one side is a compile error on the
//! other. [`ARTIFACT_SCOPE_NOTE`] is here for the same reason — the sentence a reader
//! needs in order not to over-read a pass ("the files are there and unchanged, nothing
//! about their content was checked") is written once and quoted by the checker, the
//! verification record and the turn terminal.

use serde::{Deserialize, Serialize};

/// The manifest/report schema this build writes and reads.
pub const ARTIFACT_WIRE_VERSION: &str = "pet-artifacts-v1";

/// What a verified artifacts run may be read as — and what it may not.
///
/// A command check states its own criterion, so a pass means the criterion the operator
/// wrote was met. Artifacts mode has no such criterion: the child can only establish
/// that the files this turn wrote are still there, byte-for-byte what the turn left, and
/// — for the formats it can open — structurally readable with a non-empty body (and, for
/// a Word package, with every picture it embeds resolving to a media part inside it).
/// Every record produced from it carries this sentence so a UI, a log reader or the model
/// cannot mistake it for a functional or content check.
pub const ARTIFACT_SCOPE_NOTE: &str =
    "仅产物落盘与结构核对，未执行功能/内容检查（artifacts landed and structurally checked only; \
     no functional or content check was run）";

/// What the child can say about a file's *structure*, decided by its extension.
///
/// The kind is derived from the path by [`ArtifactKind::of_path`] on both sides, so a
/// manifest never carries a kind the reader could disagree with.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ArtifactKind {
    /// An OPC package: a zip whose `word/document.xml` must parse, hold text, and embed no
    /// picture the package cannot produce.
    Docx,
    /// A text file: its bytes must decode as UTF-8 and hold non-whitespace content.
    Text,
    /// Anything else. Its digest is checked and nothing else is claimed about it.
    Other,
}

impl ArtifactKind {
    pub fn of_path(path: &str) -> ArtifactKind {
        let extension = std::path::Path::new(path)
            .extension()
            .map(|extension| extension.to_string_lossy().to_ascii_lowercase())
            .unwrap_or_default();
        match extension.as_str() {
            "docx" => ArtifactKind::Docx,
            _ if is_text_extension(&extension) => ArtifactKind::Text,
            _ => ArtifactKind::Other,
        }
    }

    /// The word this kind is described with in a record, so a reader knows what was and
    /// was not checked.
    pub fn describe(self) -> &'static str {
        match self {
            ArtifactKind::Docx => {
                "docx package (zip + word/document.xml parsed, body non-empty, every picture \
                 resolves to a media part)"
            }
            ArtifactKind::Text => "text file (UTF-8, non-empty)",
            ArtifactKind::Other => "binary or unrecognised format (digest only)",
        }
    }
}

/// The extensions whose content this build reads as text. Everything else is digested
/// and left unjudged: claiming a `.pdf` "reads correctly" because it is not empty would
/// be exactly the kind of unearned verdict this feature exists to avoid.
const TEXT_EXTENSIONS: &[&str] = &[
    "txt", "md", "markdown", "rst", "adoc", "csv", "tsv", "json", "jsonl", "ndjson", "yaml", "yml",
    "toml", "ini", "cfg", "conf", "xml", "html", "htm", "xhtml", "css", "scss", "js", "mjs", "cjs",
    "ts", "tsx", "jsx", "py", "rs", "go", "java", "kt", "kts", "c", "h", "cc", "cpp", "hpp", "cs",
    "rb", "php", "pl", "lua", "r", "jl", "swift", "scala", "sh", "bash", "zsh", "bat", "cmd",
    "ps1", "sql", "log", "tex", "bib", "svg", "srt", "vtt",
];

fn is_text_extension(extension: &str) -> bool {
    TEXT_EXTENSIONS.contains(&extension)
}

/// One file this turn wrote, and the digest the turn observed right after the write.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ArtifactEntry {
    /// The native absolute path the tool wrote.
    pub path: String,
    /// `sha256:…` as the turn read it back, or `None` when the turn's own read-back
    /// failed. `None` is never "no expectation": the checker reports it as a failure,
    /// because a write whose result could not be read back is not an artifact.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub digest: Option<String>,
}

impl ArtifactEntry {
    pub fn new(path: impl Into<String>, digest: Option<String>) -> ArtifactEntry {
        ArtifactEntry {
            path: path.into(),
            digest,
        }
    }

    pub fn kind(&self) -> ArtifactKind {
        ArtifactKind::of_path(&self.path)
    }
}

/// What the harness hands the checker: this turn's writes, last write per path.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ArtifactManifest {
    pub version: String,
    /// Traceability only: the report says which turn it belongs to. The checker decides
    /// nothing from it.
    pub turn_id: String,
    pub entries: Vec<ArtifactEntry>,
}

impl ArtifactManifest {
    pub fn new(turn_id: impl Into<String>, entries: Vec<ArtifactEntry>) -> ArtifactManifest {
        ArtifactManifest {
            version: ARTIFACT_WIRE_VERSION.to_string(),
            turn_id: turn_id.into(),
            entries,
        }
    }
}

/// One check the child performed. `Ok` is the only status that may contribute to a pass.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ArtifactStatus {
    /// Exists, its bytes hash to the expected digest, and any structural check passed.
    Ok,
    /// The turn recorded this path but nothing is there now.
    Missing,
    /// The file is there and its bytes are not the bytes the turn left.
    DigestChanged,
    /// The file exists but could not be read.
    Unreadable,
    /// The turn could not read the file back after its own write, so there is no
    /// expectation to compare against.
    DigestUnknown,
    /// A text artifact whose bytes are not valid UTF-8.
    NotText,
    /// A text artifact with no non-whitespace content.
    EmptyText,
    /// A `.docx` that cannot be opened as a zip, has no `word/document.xml`, or whose
    /// document part does not parse.
    Unparsable,
    /// A `.docx` that parses but whose body holds no text.
    EmptyBody,
    /// A `.docx` whose body embeds a picture that the package cannot produce: the
    /// reference names no relationship, or the relationship points at a part that is not
    /// in the zip. Such a document opens and re-opens in Word as a file to be repaired.
    BrokenImageReference,
}

impl ArtifactStatus {
    pub fn is_pass(self) -> bool {
        matches!(self, ArtifactStatus::Ok)
    }

    /// The reason code a failing check is reported under.
    pub fn reason_code(self) -> &'static str {
        match self {
            ArtifactStatus::Ok => "artifact_ok",
            ArtifactStatus::Missing => "artifact_missing",
            ArtifactStatus::DigestChanged => "artifact_digest_changed",
            ArtifactStatus::Unreadable => "artifact_unreadable",
            ArtifactStatus::DigestUnknown => "artifact_digest_unknown",
            ArtifactStatus::NotText => "artifact_not_text",
            ArtifactStatus::EmptyText => "artifact_empty_text",
            ArtifactStatus::Unparsable => "artifact_unparsable",
            ArtifactStatus::EmptyBody => "artifact_empty_body",
            ArtifactStatus::BrokenImageReference => "artifact_image_reference_broken",
        }
    }
}

/// What the child found for one entry.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ArtifactCheck {
    pub path: String,
    pub kind: ArtifactKind,
    pub status: ArtifactStatus,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub expected_digest: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub observed_digest: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub bytes: Option<u64>,
    /// One line, ready to be shown to a model or a human: what was read and why it did
    /// or did not pass.
    pub detail: String,
}

/// The child's whole answer. `ok` is the verdict the caller reads; `checks` is why.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ArtifactReport {
    pub version: String,
    /// True only when every entry passed. An empty manifest is not a pass.
    pub ok: bool,
    /// The version of the binary that produced this report: the record names the exact
    /// checker that ran, not the version of whatever spawned it.
    pub checker_version: String,
    /// [`ARTIFACT_SCOPE_NOTE`], echoed by the checker itself so every consumer quotes
    /// one source rather than a copy.
    pub scope: String,
    pub checked: usize,
    pub failures: usize,
    pub checks: Vec<ArtifactCheck>,
}

// ---------------------------------------------------------------------------
// What an execution changed in the workspace
// ---------------------------------------------------------------------------
//
// A tool whose side effect is a *program* has no path it could name in `prepare`: the
// command decides what it writes. The attribution therefore cannot come from the model's
// text and cannot come from the command's own claim either — the only honest source is a
// before/after comparison of the workspace, computed by the harness's own code around the
// execution. That is what this block carries: two scans of the same tree and the
// difference between them, per-file digests included.
//
// It travels in `ToolExecution::details` under [`WORKSPACE_CHANGES_KEY`] and is read
// back by `pet_loop::TurnSession`, which turns the added and modified files into the
// turn's artifact ledger. The types live here, next to [`ArtifactEntry`], so the writer
// (the tool) and the reader (the loop) cannot drift.

/// The schema version of the attribution block below.
pub const WORKSPACE_CHANGES_VERSION: &str = "pet-workspace-changes-v1";

/// The `details` key the block is written under.
pub const WORKSPACE_CHANGES_KEY: &str = "workspaceChanges";

/// The most files one scan fingerprint.
pub const WORKSPACE_SCAN_MAX_FILES: usize = 4_096;

/// The largest single file one scan digests.
pub const WORKSPACE_SCAN_MAX_FILE_BYTES: u64 = 16 * 1024 * 1024;

/// The most bytes one scan reads, in total. A tree of many small files is bounded by
/// [`WORKSPACE_SCAN_MAX_FILES`]; a tree of large ones is bounded here, so a scan can never
/// become the slowest part of a tool call.
pub const WORKSPACE_SCAN_MAX_TOTAL_BYTES: u64 = 256 * 1024 * 1024;

/// Why one directory entry was left out of a scan.
///
/// Every refusal is reported rather than silently dropped: "this file is not in the list"
/// and "this file was never looked at" are different facts, and only the first one is a
/// statement about the workspace.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkspaceScanRefusal {
    /// A symlink or a junction. Never followed: a link inside the workspace can point
    /// outside it, and a link to an ancestor would make the walk endless.
    Link,
    /// The entry resolves to a path outside the scanned root.
    OutsideWorkspace,
    /// Larger than [`WORKSPACE_SCAN_MAX_FILE_BYTES`].
    TooLarge,
    /// The scan reached one of its own ceilings and stopped looking.
    LimitReached,
    /// The turn was cancelled while the scan was running.
    Cancelled,
    /// Present but not readable (a lock, a permission, an entry that vanished mid-walk).
    Unreadable,
}

impl WorkspaceScanRefusal {
    pub fn reason_code(self) -> &'static str {
        match self {
            WorkspaceScanRefusal::Link => "workspace_link_not_followed",
            WorkspaceScanRefusal::OutsideWorkspace => "workspace_path_outside_root",
            WorkspaceScanRefusal::TooLarge => "workspace_file_too_large",
            WorkspaceScanRefusal::LimitReached => "workspace_scan_limit_reached",
            WorkspaceScanRefusal::Cancelled => "workspace_scan_cancelled",
            WorkspaceScanRefusal::Unreadable => "workspace_entry_unreadable",
        }
    }
}

/// One entry a scan refused, with the reason it refused it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceRefusedEntry {
    /// Absolute path, forward slashes, as the scan saw it.
    pub path: String,
    pub reason: WorkspaceScanRefusal,
}

/// What one scan covered.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceScanSummary {
    /// Files fingerprinted.
    pub files: usize,
    /// Bytes fingerprinted.
    pub bytes: u64,
    /// True when the walk stopped before the tree ended. `false` is what makes "nothing
    /// changed" a claim about the whole tree rather than about the part that was read.
    pub truncated: bool,
    /// How many entries were refused (see `refused` on the containing block).
    pub refused: usize,
    pub duration_ms: u64,
}

/// One file and the digest of its bytes.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceFileFingerprint {
    /// Absolute path, forward slashes, in the form the artifact manifest and the checker
    /// both take.
    pub path: String,
    pub sha256: String,
    pub bytes: u64,
}

/// One file whose bytes differ between the two scans.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceFileChange {
    pub path: String,
    pub sha256: String,
    pub bytes: u64,
    /// The digest the file had before the execution. Kept so a reader can tell an
    /// overwrite of an empty file from a rewrite of a real one without a second scan.
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub previous_sha256: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub previous_bytes: Option<u64>,
}

/// The attribution block: two scans of one workspace and the difference between them.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkspaceChanges {
    pub version: String,
    /// The tool that produced the block (`exec.run`).
    pub tool: String,
    /// The operation the block belongs to: the execution, not the turn.
    pub operation_id: String,
    /// The scanned root, as displayed.
    pub root: String,
    pub before: WorkspaceScanSummary,
    pub after: WorkspaceScanSummary,
    /// Files that were not there before the execution.
    pub added: Vec<WorkspaceFileFingerprint>,
    /// Files that were there and whose bytes changed.
    pub modified: Vec<WorkspaceFileChange>,
    /// Files that were there and are gone. Reported, never an artifact: a check cannot
    /// verify the digest of a file that no longer exists.
    pub removed: Vec<WorkspaceFileFingerprint>,
    /// Entries either scan refused, in path order.
    pub refused: Vec<WorkspaceRefusedEntry>,
    /// True only when both scans reached the end of the tree and neither refused an entry
    /// it could not measure, so `added`/`modified`/`removed` are the complete difference
    /// and not the part that was read.
    pub complete: bool,
}

impl WorkspaceChanges {
    /// Reads (and thereby validates) the attribution block out of a tool execution's
    /// details. A block of another version, or one that does not parse, is `None`: a tool
    /// that reports a shape this build does not understand contributes no artifacts
    /// rather than half of some.
    pub fn from_details(details: &serde_json::Value) -> Option<WorkspaceChanges> {
        let value = details.get(WORKSPACE_CHANGES_KEY)?;
        let changes: WorkspaceChanges = serde_json::from_value(value.clone()).ok()?;
        (changes.version == WORKSPACE_CHANGES_VERSION).then_some(changes)
    }

    /// The files this execution left behind: added first, then modified, each group in
    /// path order. Removed files are not here — there is nothing left to check.
    pub fn touched(&self) -> Vec<(&str, &str)> {
        self.added
            .iter()
            .map(|file| (file.path.as_str(), file.sha256.as_str()))
            .chain(
                self.modified
                    .iter()
                    .map(|file| (file.path.as_str(), file.sha256.as_str())),
            )
            .collect()
    }

    /// How many files the execution added or changed.
    pub fn changed(&self) -> usize {
        self.added.len() + self.modified.len()
    }
}
