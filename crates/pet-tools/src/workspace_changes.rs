//! What one execution changed in the workspace, computed around the execution itself.
//!
//! `exec.run` has no target path: the program decides what it writes. An artifacts check
//! still has to be able to stand on the files the turn produced, so the attribution has to
//! come from somewhere the model cannot author. It comes from here — two scans of the same
//! tree, one taken before the child starts and one after it is reaped, and the difference
//! between them with a digest for every file.
//!
//! The scan is bounded in five ways, because it runs around a tool call and must not
//! become the expensive part of one:
//!
//! * a file ceiling ([`WORKSPACE_SCAN_MAX_FILES`]) and a byte ceiling
//!   ([`WORKSPACE_SCAN_MAX_TOTAL_BYTES`]) — a huge tree ends the walk instead of the
//!   budget, and the summary says it was cut short;
//! * a per-file ceiling ([`WORKSPACE_SCAN_MAX_FILE_BYTES`]) — a large file is refused, not
//!   digested;
//! * a deadline — a slow share ends the walk rather than the turn;
//! * dependency and cache directories are never entered, so `node_modules`, `target` or an
//!   installed Playwright browser cannot turn a one-file experiment into a
//!   ten-thousand-file scan.
//!
//! Two more rules matter for what a scan may *claim*. Links are never followed: a
//! junction inside the workspace can point anywhere, so every entry is resolved and one
//! that lands outside the root is refused rather than attributed. And a walk that stopped
//! early reports `truncated`, because "no file changed" is only a statement about the tree
//! if the whole tree was read.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::path::PathBuf;
use std::time::{Duration, Instant};

use pet_kernel::artifacts::{
    WorkspaceChanges, WorkspaceFileChange, WorkspaceFileFingerprint, WorkspaceRefusedEntry,
    WorkspaceScanRefusal, WorkspaceScanSummary, WORKSPACE_CHANGES_VERSION,
    WORKSPACE_SCAN_MAX_FILES, WORKSPACE_SCAN_MAX_FILE_BYTES, WORKSPACE_SCAN_MAX_TOTAL_BYTES,
};
use pet_kernel::canonical::sha256_digest;
use pet_kernel::CancelToken;

/// Directories a scan never enters.
///
/// Only dependency and cache trees are here. A build *output* directory (`build`,
/// `dist`, `out`) is deliberately not: those are where an experiment's deliverable
/// often lands, and skipping them would hide the very files the check exists to see.
///
/// `.browsers` is Playwright's default in-workspace browser install: hundreds of
/// downloaded files, several of them large binaries, none of them a deliverable of the
/// execution that installed them.
const SKIPPED_DIRS: [&str; 14] = [
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".browsers",
    ".dsh-delivery-evidence",
    "__pycache__",
    "venv",
    ".venv",
    ".mypy_cache",
    ".pytest_cache",
    ".tox",
    "target",
    ".gradle",
];

/// How long one scan may take.
const SCAN_DEADLINE: Duration = Duration::from_millis(5_000);

/// Everything the two scans and their difference are computed under.
#[derive(Clone, Copy, Debug)]
pub(crate) struct ScanLimits {
    pub max_files: usize,
    pub max_file_bytes: u64,
    pub max_total_bytes: u64,
    pub deadline: Duration,
}

impl Default for ScanLimits {
    fn default() -> ScanLimits {
        ScanLimits {
            max_files: WORKSPACE_SCAN_MAX_FILES,
            max_file_bytes: WORKSPACE_SCAN_MAX_FILE_BYTES,
            max_total_bytes: WORKSPACE_SCAN_MAX_TOTAL_BYTES,
            deadline: SCAN_DEADLINE,
        }
    }
}

/// One file as a scan found it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Fingerprint {
    pub sha256: String,
    pub bytes: u64,
}

/// One scan of one tree.
#[derive(Clone, Debug)]
pub(crate) struct Snapshot {
    /// The root as displayed (absolute, forward slashes).
    pub root: String,
    /// Every file kept, keyed by its absolute display path; path order.
    pub files: BTreeMap<String, Fingerprint>,
    pub summary: WorkspaceScanSummary,
    pub refused: Vec<WorkspaceRefusedEntry>,
}

/// One scan of `root`, bounded as this module documents.
///
/// `root` is the workspace as displayed (absolute, forward slashes). Every path in the
/// result is absolute and forward-slashed, which is the form the artifact manifest and
/// the checker both take, so a ledger entry needs no rewriting between the two.
pub(crate) fn scan(root: &str, limits: &ScanLimits, cancel: &CancelToken) -> Snapshot {
    let started = Instant::now();
    pet_kernel::failpoint::hit(&format!("workspace_changes.scan.after_start.{root}"));
    let deadline = started + limits.deadline;
    let display_root = root.trim_end_matches('/').to_string();
    let physical_root = crate::resolve_physical(&display_root);
    let root_key = containment_key(&physical_root);
    let mut files: BTreeMap<String, Fingerprint> = BTreeMap::new();
    let mut refused: Vec<WorkspaceRefusedEntry> = Vec::new();
    let mut bytes: u64 = 0;
    let mut truncated = false;
    let mut visited: BTreeSet<String> = BTreeSet::from([root_key.clone()]);
    let mut stack: Vec<(PathBuf, String)> = vec![(PathBuf::from(&physical_root), String::new())];
    'walk: while let Some((directory, prefix)) = stack.pop() {
        let directory_key = entry_key(&display_root, &prefix);
        if cancel.is_cancelled() {
            truncated = true;
            refused.push(refused_entry(
                directory_key,
                WorkspaceScanRefusal::Cancelled,
            ));
            break;
        }
        if Instant::now() >= deadline {
            truncated = true;
            refused.push(refused_entry(
                directory_key,
                WorkspaceScanRefusal::LimitReached,
            ));
            break;
        }
        let read = match std::fs::read_dir(&directory) {
            Ok(read) => read,
            Err(_) => {
                refused.push(refused_entry(
                    directory_key,
                    WorkspaceScanRefusal::Unreadable,
                ));
                continue;
            }
        };
        // Sorted, so two scans of one unchanged tree compare equal even when the file
        // system hands the entries back in a different order.
        let mut entries: Vec<std::fs::DirEntry> = read.flatten().collect();
        entries.sort_by_key(|entry| entry.file_name());
        for entry in entries {
            let name = entry.file_name().to_string_lossy().to_string();
            let relative = if prefix.is_empty() {
                name.clone()
            } else {
                format!("{prefix}/{name}")
            };
            let key = entry_key(&display_root, &relative);
            let Ok(file_type) = entry.file_type() else {
                refused.push(refused_entry(key, WorkspaceScanRefusal::Unreadable));
                continue;
            };
            // A link is never followed. Following one would let the walk read bytes the
            // fence exists to keep out, and a link to an ancestor would make it endless.
            if file_type.is_symlink() {
                refused.push(refused_entry(key, WorkspaceScanRefusal::Link));
                continue;
            }
            // Resolve the entry: on Windows a junction is a reparse point rather than a
            // symlink, so `file_type` alone would let it carry the walk out of the root.
            let Ok(canonical) = entry.path().canonicalize() else {
                refused.push(refused_entry(key, WorkspaceScanRefusal::Unreadable));
                continue;
            };
            let canonical_display =
                pet_kernel::paths::strip_verbatim(&canonical.display().to_string());
            let canonical_key = containment_key(&canonical_display);
            if !inside_root(&canonical_key, &root_key) {
                refused.push(refused_entry(key, WorkspaceScanRefusal::OutsideWorkspace));
                continue;
            }
            if file_type.is_dir() {
                if SKIPPED_DIRS.contains(&name.as_str()) {
                    continue;
                }
                // A directory already visited is a link back to one — through a junction
                // that resolves inside the root, or a bind-mount — not new ground.
                if !visited.insert(canonical_key) {
                    refused.push(refused_entry(key, WorkspaceScanRefusal::Link));
                    continue;
                }
                stack.push((canonical, relative));
                continue;
            }
            if !file_type.is_file() {
                refused.push(refused_entry(key, WorkspaceScanRefusal::Unreadable));
                continue;
            }
            let Ok(metadata) = entry.metadata() else {
                refused.push(refused_entry(key, WorkspaceScanRefusal::Unreadable));
                continue;
            };
            if metadata.len() > limits.max_file_bytes {
                refused.push(refused_entry(key, WorkspaceScanRefusal::TooLarge));
                continue;
            }
            if files.len() >= limits.max_files
                || bytes.saturating_add(metadata.len()) > limits.max_total_bytes
            {
                truncated = true;
                refused.push(refused_entry(key, WorkspaceScanRefusal::LimitReached));
                break 'walk;
            }
            match std::fs::read(&canonical) {
                // The length is taken from the bytes that were hashed, not from the
                // metadata that was read before them: a file still being written by the
                // program would otherwise be recorded under a size it no longer has.
                Ok(content) if content.len() as u64 <= limits.max_file_bytes => {
                    bytes += content.len() as u64;
                    files.insert(
                        key,
                        Fingerprint {
                            sha256: sha256_digest(&content),
                            bytes: content.len() as u64,
                        },
                    );
                }
                Ok(_) => refused.push(refused_entry(key, WorkspaceScanRefusal::TooLarge)),
                Err(_) => refused.push(refused_entry(key, WorkspaceScanRefusal::Unreadable)),
            }
        }
    }
    let file_count = files.len();
    Snapshot {
        root: display_root,
        files,
        summary: WorkspaceScanSummary {
            files: file_count,
            bytes,
            truncated,
            refused: refused.len(),
            duration_ms: started.elapsed().as_millis() as u64,
        },
        refused,
    }
}

/// The difference between two scans of the same root.
///
/// `removed` is only computed when both scans reached the end of the tree and neither
/// refused an entry it could not measure: a file that a truncated walk did not reach, or
/// one the scan refused to digest, is not a file that vanished, and reporting it as
/// removed would be a claim the scan cannot support. For the same reason `complete` is
/// false when either scan refused an entry: the lists are then not the whole difference.
pub(crate) fn changes(
    tool: &str,
    operation_id: &str,
    before: &Snapshot,
    after: &Snapshot,
) -> WorkspaceChanges {
    let complete = !before.summary.truncated
        && !after.summary.truncated
        && before.refused.is_empty()
        && after.refused.is_empty();
    // Paths are compared by file identity (`containment_key`), not by raw string:
    // on Windows a case-only rename is the same file and must stay a modification
    // carrying the old digest instead of one `added` plus one `removed` pair.
    let before_by_identity: HashMap<String, (&String, &Fingerprint)> = before
        .files
        .iter()
        .map(|(path, fingerprint)| (containment_key(path), (path, fingerprint)))
        .collect();
    let after_identities: BTreeSet<String> = after
        .files
        .keys()
        .map(|path| containment_key(path))
        .collect();
    let mut added = Vec::new();
    let mut modified = Vec::new();
    for (path, fingerprint) in &after.files {
        let identity = containment_key(path);
        match before_by_identity.get(&identity) {
            None => added.push(WorkspaceFileFingerprint {
                path: path.clone(),
                sha256: fingerprint.sha256.clone(),
                bytes: fingerprint.bytes,
            }),
            Some((previous_path, previous))
                if previous.sha256 != fingerprint.sha256
                    || previous_path.as_str() != path.as_str() =>
            {
                modified.push(WorkspaceFileChange {
                    path: path.clone(),
                    sha256: fingerprint.sha256.clone(),
                    bytes: fingerprint.bytes,
                    previous_sha256: Some(previous.sha256.clone()),
                    previous_bytes: Some(previous.bytes),
                })
            }
            Some(_) => {}
        }
    }
    let mut removed = Vec::new();
    if complete {
        for (path, fingerprint) in &before.files {
            if !after_identities.contains(&containment_key(path)) {
                removed.push(WorkspaceFileFingerprint {
                    path: path.clone(),
                    sha256: fingerprint.sha256.clone(),
                    bytes: fingerprint.bytes,
                });
            }
        }
    }
    let mut refused: Vec<WorkspaceRefusedEntry> = before
        .refused
        .iter()
        .chain(after.refused.iter())
        .cloned()
        .collect();
    refused.sort_by(|left, right| left.path.cmp(&right.path));
    refused.dedup();
    WorkspaceChanges {
        version: WORKSPACE_CHANGES_VERSION.to_string(),
        tool: tool.to_string(),
        operation_id: operation_id.to_string(),
        root: after.root.clone(),
        before: before.summary.clone(),
        after: after.summary.clone(),
        added,
        modified,
        removed,
        refused,
        complete,
    }
}

/// Whether the broad workspace scan visits `path` when rooted at `root`.
///
/// The walk skips [`SKIPPED_DIRS`] on purpose, so a path under one of them is never
/// fingerprinted by the broad scan. This exposes that same rule to capacity decisions for
/// point fingerprinting without introducing a second list.
pub fn path_is_covered_by_scan(root: &str, path: &str) -> bool {
    let root_display = pet_kernel::paths::display_path(std::path::Path::new(root));
    let path_display = pet_kernel::paths::display_path(std::path::Path::new(path));
    path_is_covered_by_scan_display(&root_display, &path_display)
}

/// Same rule as [`path_is_covered_by_scan`] for callers that already hold display forms
/// (absolute, forward-slashed): it performs no filesystem canonicalization.
pub fn path_is_covered_by_scan_display(root_display: &str, path_display: &str) -> bool {
    let root_key = containment_key(root_display);
    let path_key = containment_key(path_display);
    let root_key = root_key.trim_end_matches('/');
    let Some(rest) = path_key.strip_prefix(root_key) else {
        return false;
    };
    let Some(relative) = rest.strip_prefix('/') else {
        return false;
    };
    if relative.is_empty() {
        return false;
    }
    !relative
        .split('/')
        .any(|component| SKIPPED_DIRS.contains(&component))
}

fn entry_key(root: &str, relative: &str) -> String {
    if relative.is_empty() {
        root.to_string()
    } else {
        format!("{root}/{relative}")
    }
}

fn refused_entry(path: String, reason: WorkspaceScanRefusal) -> WorkspaceRefusedEntry {
    WorkspaceRefusedEntry { path, reason }
}

/// The form two paths are compared in. Windows paths are compared case-insensitively
/// because the file system is.
fn containment_key(path: &str) -> String {
    let text = pet_kernel::paths::strip_verbatim(path)
        .trim_end_matches('/')
        .to_string();
    if cfg!(windows) {
        text.to_lowercase()
    } else {
        text
    }
}

fn inside_root(candidate: &str, root: &str) -> bool {
    candidate == root
        || candidate
            .strip_prefix(root)
            .map(|rest| rest.starts_with('/'))
            .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    fn temp_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "pet-scan-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("temp dir");
        dir
    }

    fn write(path: &Path, bytes: &[u8]) {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).expect("parent");
        }
        std::fs::write(path, bytes).expect("write");
    }

    fn key(root: &Path, relative: &str) -> String {
        format!(
            "{}/{relative}",
            pet_kernel::paths::display_path(root).trim_end_matches('/')
        )
    }

    fn scan_of(root: &Path, limits: ScanLimits) -> Snapshot {
        scan(
            &pet_kernel::paths::display_path(root),
            &limits,
            &CancelToken::new(),
        )
    }

    #[test]
    fn every_file_under_the_root_is_fingerprinted_with_its_digest() {
        let root = temp_dir("fingerprint");
        write(&root.join("report.py"), b"print('hi')\n");
        write(
            &root.join("figures").join("plot.png"),
            b"\x89PNG\r\n\x1a\n\x00\x00",
        );
        let snapshot = scan_of(&root, ScanLimits::default());
        assert_eq!(snapshot.files.len(), 2, "{:?}", snapshot.files.keys());
        let code = &snapshot.files[&key(&root, "report.py")];
        assert_eq!(code.sha256, sha256_digest(b"print('hi')\n"));
        assert_eq!(code.bytes, 12);
        let figure = &snapshot.files[&key(&root, "figures/plot.png")];
        assert_eq!(figure.sha256, sha256_digest(b"\x89PNG\r\n\x1a\n\x00\x00"));
        assert_eq!(snapshot.summary.files, 2);
        assert_eq!(snapshot.summary.bytes, 22);
        assert!(!snapshot.summary.truncated);
        assert!(snapshot.refused.is_empty(), "{:?}", snapshot.refused);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn scan_coverage_follows_the_same_skipped_directory_list() {
        let root = temp_dir("coverage");
        let display_root = pet_kernel::paths::display_path(&root);
        assert!(path_is_covered_by_scan(
            &display_root,
            &key(&root, "src/main.rs")
        ));
        assert!(!path_is_covered_by_scan(
            &display_root,
            &key(&root, "target/report.txt")
        ));
        assert!(!path_is_covered_by_scan(
            &display_root,
            &key(&root, "node_modules/pkg/index.js")
        ));
        assert!(
            !path_is_covered_by_scan(
                &display_root,
                &key(&root, ".browsers/chromium-1200/chrome-win/chrome.exe")
            ),
            "an installed browser is a dependency, not a deliverable"
        );
        assert!(
            path_is_covered_by_scan(&display_root, &key(&root, "build/report.html")),
            "a build output directory stays covered"
        );
        assert!(
            path_is_covered_by_scan(&display_root, &key(&root, "dist/app.js")),
            "a dist output directory stays covered"
        );
        assert!(!path_is_covered_by_scan(
            &display_root,
            "/somewhere/else/outside.txt"
        ));
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_playwright_browser_install_is_not_walked_but_deliverables_are() {
        let root = temp_dir("browsers");
        let binary: Vec<u8> = (0..4096u32).map(|index| (index % 251) as u8).collect();
        write(
            &root
                .join(".browsers")
                .join("chromium-1200")
                .join("chrome-win")
                .join("chrome.exe"),
            &binary,
        );
        write(
            &root
                .join(".browsers")
                .join("chromium-1200")
                .join("INSTALLATION_COMPLETE"),
            b"",
        );
        write(&root.join("dist").join("app.js"), b"console.log('ok')\n");
        write(&root.join("build").join("report.html"), b"<html></html>\n");
        write(&root.join("report.md"), b"# report\n");

        let snapshot = scan_of(&root, ScanLimits::default());
        assert!(
            !snapshot
                .files
                .keys()
                .any(|path| path.contains("/.browsers/")),
            "an installed browser is never fingerprinted: {:?}",
            snapshot.files.keys()
        );
        assert!(
            snapshot.refused.is_empty(),
            "a skipped directory is not a refusal: {:?}",
            snapshot.refused
        );
        let dist = &snapshot.files[&key(&root, "dist/app.js")];
        assert_eq!(dist.sha256, sha256_digest(b"console.log('ok')\n"));
        assert_eq!(dist.bytes, 18);
        assert_eq!(
            snapshot.files[&key(&root, "build/report.html")].sha256,
            sha256_digest(b"<html></html>\n")
        );
        assert_eq!(
            snapshot.files[&key(&root, "report.md")].sha256,
            sha256_digest(b"# report\n")
        );
        assert_eq!(snapshot.summary.files, 3, "{:?}", snapshot.files.keys());
        assert_eq!(snapshot.summary.bytes, 18 + 14 + 9);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_browser_install_between_scans_neither_changes_nor_empties_the_difference() {
        let root = temp_dir("browsers-difference");
        write(&root.join("dist").join("app.js"), b"console.log('ok')\n");
        let limits = ScanLimits {
            // Real chromium binaries are far over this; the ceiling is only here to show
            // that an unskipped binary would be refused and leave the difference partial.
            max_file_bytes: 32,
            ..ScanLimits::default()
        };
        let before = scan_of(&root, limits);
        let before_fingerprint = before.files[&key(&root, "dist/app.js")].clone();
        write(
            &root
                .join(".browsers")
                .join("chromium-1200")
                .join("chrome-win")
                .join("chrome.exe"),
            &[7u8; 64],
        );
        let after = scan_of(&root, limits);
        assert!(after.refused.is_empty(), "{:?}", after.refused);
        assert_eq!(
            after.files[&key(&root, "dist/app.js")],
            before_fingerprint,
            "installing a browser must not change a deliverable's fingerprint"
        );
        let changes = changes("exec.run", "operation:o1", &before, &after);
        assert!(changes.added.is_empty(), "{:?}", changes.added);
        assert!(changes.modified.is_empty(), "{:?}", changes.modified);
        assert!(changes.removed.is_empty(), "{:?}", changes.removed);
        assert!(
            changes.complete,
            "an installed browser that was never read leaves the difference complete"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn dependency_and_cache_directories_are_never_walked() {
        let root = temp_dir("skipped");
        write(&root.join("main.py"), b"x = 1\n");
        write(&root.join("node_modules").join("dep.js"), b"module\n");
        write(&root.join("target").join("debug").join("app"), b"bin\n");
        write(&root.join(".git").join("config"), b"[core]\n");
        write(&root.join("__pycache__").join("main.pyc"), b"bytecode\n");
        let snapshot = scan_of(&root, ScanLimits::default());
        assert_eq!(
            snapshot.files.keys().cloned().collect::<Vec<_>>(),
            vec![key(&root, "main.py")],
            "only the workspace's own file may be fingerprinted"
        );
        assert!(
            snapshot.refused.is_empty(),
            "a skipped directory is not a refusal: {:?}",
            snapshot.refused
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn ordinary_extra_directories_stay_covered() {
        let root = temp_dir("ordinary-dirs");
        write(&root.join("qa").join("check.py"), b"assert 1\n");
        write(&root.join("shots").join("shot.png"), b"\x89PNG");
        write(&root.join("assets").join("logo.svg"), b"<svg/>");
        let snapshot = scan_of(&root, ScanLimits::default());
        assert_eq!(
            snapshot.files.keys().cloned().collect::<Vec<_>>(),
            vec![
                key(&root, "assets/logo.svg"),
                key(&root, "qa/check.py"),
                key(&root, "shots/shot.png"),
            ],
            "only dependency and cache trees are skipped, never ordinary project directories"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_file_over_the_per_file_ceiling_is_refused_rather_than_digested() {
        let root = temp_dir("too-large");
        write(&root.join("small.txt"), b"tiny");
        write(&root.join("archive.bin"), &[7u8; 64]);
        let limits = ScanLimits {
            max_file_bytes: 16,
            ..ScanLimits::default()
        };
        let snapshot = scan_of(&root, limits);
        assert!(snapshot.files.contains_key(&key(&root, "small.txt")));
        assert!(
            !snapshot.files.contains_key(&key(&root, "archive.bin")),
            "an oversized file has no digest a check could stand on"
        );
        assert!(
            snapshot
                .refused
                .iter()
                .any(|entry| entry.path == key(&root, "archive.bin")
                    && entry.reason == WorkspaceScanRefusal::TooLarge),
            "{:?}",
            snapshot.refused
        );
        assert_eq!(snapshot.summary.files, 1);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_refused_file_keeps_the_difference_from_claiming_completeness() {
        let root = temp_dir("refused-complete");
        write(&root.join("archive.bin"), &[7u8; 64]);
        let limits = ScanLimits {
            max_file_bytes: 16,
            ..ScanLimits::default()
        };
        let before = scan_of(&root, limits);
        write(&root.join("archive.bin"), &[9u8; 64]);
        let after = scan_of(&root, limits);
        let changes = changes("exec.run", "operation:o1", &before, &after);
        assert!(
            !changes.complete,
            "a file the scan refused to digest leaves the difference incomplete"
        );
        assert!(changes.added.is_empty());
        assert!(changes.modified.is_empty());
        assert!(changes.removed.is_empty());
        assert!(changes
            .refused
            .iter()
            .any(|entry| entry.reason == WorkspaceScanRefusal::TooLarge));
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn the_file_ceiling_stops_the_walk_and_says_the_scan_is_truncated() {
        let root = temp_dir("many-files");
        for index in 0..6 {
            write(&root.join(format!("file{index}.txt")), b"x");
        }
        let limits = ScanLimits {
            max_files: 2,
            ..ScanLimits::default()
        };
        let snapshot = scan_of(&root, limits);
        assert_eq!(snapshot.files.len(), 2, "the ceiling bounds the walk");
        assert!(
            snapshot.summary.truncated,
            "a scan that stopped early must say so"
        );
        assert!(
            snapshot
                .refused
                .iter()
                .any(|entry| entry.reason == WorkspaceScanRefusal::LimitReached),
            "{:?}",
            snapshot.refused
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_link_out_of_the_root_is_not_followed() {
        let root = temp_dir("link-escape");
        let outside = temp_dir("link-escape-outside");
        write(&outside.join("secret.txt"), b"outside the fence\n");
        write(&root.join("inside.txt"), b"inside\n");
        let link = root.join("escape");
        assert!(
            crate::test_support::link_dir(&outside, &link),
            "this platform refused to create a directory link, so the escape guard cannot be \
             shown to work"
        );
        let snapshot = scan_of(&root, ScanLimits::default());
        assert!(
            !snapshot
                .files
                .keys()
                .any(|path| path.contains("escape/secret.txt")),
            "a file reached through a link out of the root must not be fingerprinted: {:?}",
            snapshot.files.keys()
        );
        assert!(
            snapshot
                .refused
                .iter()
                .any(|entry| entry.path.contains("escape")
                    && matches!(
                        entry.reason,
                        WorkspaceScanRefusal::Link | WorkspaceScanRefusal::OutsideWorkspace
                    )),
            "the link itself must be reported: {:?}",
            snapshot.refused
        );
        let _ = std::fs::remove_dir_all(&root);
        let _ = std::fs::remove_dir_all(&outside);
    }

    #[test]
    fn an_unchanged_tree_produces_no_changes() {
        let root = temp_dir("no-changes");
        write(&root.join("report.py"), b"print('hi')\n");
        let before = scan_of(&root, ScanLimits::default());
        let after = scan_of(&root, ScanLimits::default());
        let changes = changes("exec.run", "operation:o1", &before, &after);
        assert!(changes.added.is_empty(), "{:?}", changes.added);
        assert!(changes.modified.is_empty(), "{:?}", changes.modified);
        assert!(changes.removed.is_empty(), "{:?}", changes.removed);
        assert_eq!(changes.changed(), 0);
        assert!(changes.complete, "both scans read the whole tree");
        assert_eq!(changes.version, WORKSPACE_CHANGES_VERSION);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn changes_name_an_added_file_and_an_overwritten_one_with_both_digests() {
        let root = temp_dir("changes");
        write(&root.join("report.txt"), b"the first draft");
        let before = scan_of(&root, ScanLimits::default());
        write(&root.join("report.txt"), b"a later edit");
        write(&root.join("gen.py"), b"print(1)\n");
        let after = scan_of(&root, ScanLimits::default());
        let changes = changes("exec.run", "operation:o1", &before, &after);

        assert_eq!(changes.added.len(), 1, "{:?}", changes.added);
        assert_eq!(changes.added[0].path, key(&root, "gen.py"));
        assert_eq!(changes.added[0].sha256, sha256_digest(b"print(1)\n"));

        assert_eq!(changes.modified.len(), 1, "{:?}", changes.modified);
        let modified = &changes.modified[0];
        assert_eq!(modified.path, key(&root, "report.txt"));
        assert_eq!(modified.sha256, sha256_digest(b"a later edit"));
        assert_eq!(
            modified.previous_sha256.as_deref(),
            Some(sha256_digest(b"the first draft").as_str())
        );
        assert_eq!(modified.previous_bytes, Some(15));
        assert_eq!(changes.changed(), 2);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_removed_file_is_reported_but_is_not_something_a_check_can_stand_on() {
        let root = temp_dir("removed");
        write(&root.join("temp.bin"), b"scratch");
        write(&root.join("keep.txt"), b"kept");
        let before = scan_of(&root, ScanLimits::default());
        std::fs::remove_file(root.join("temp.bin")).expect("remove");
        let after = scan_of(&root, ScanLimits::default());
        let changes = changes("exec.run", "operation:o1", &before, &after);
        assert_eq!(changes.removed.len(), 1);
        assert_eq!(changes.removed[0].path, key(&root, "temp.bin"));
        assert_eq!(changes.removed[0].sha256, sha256_digest(b"scratch"));
        assert!(
            changes.touched().is_empty(),
            "a file that is gone cannot be verified"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[cfg(windows)]
    #[test]
    fn a_case_only_rename_keeps_the_old_digest_on_the_same_identity() {
        let root = temp_dir("case-rename");
        write(&root.join("Notes.md"), b"first");
        let before = scan_of(&root, ScanLimits::default());
        let rename_from = root.join("Notes.md");
        let temp = root.join("rename-temp.md");
        let rename_to = root.join("notes.md");
        std::fs::rename(&rename_from, &temp).expect("rename away");
        std::fs::rename(&temp, &rename_to).expect("rename case");
        write(&rename_to, b"second");
        let after = scan_of(&root, ScanLimits::default());
        let changes = changes("exec.run", "operation:o1", &before, &after);

        assert!(
            changes.added.is_empty(),
            "a case-only rename is the same file identity, not an added file: {:?}",
            changes.added
        );
        assert!(
            changes.removed.is_empty(),
            "a case-only rename must not report the old-case name as removed: {:?}",
            changes.removed
        );
        assert_eq!(changes.modified.len(), 1, "{:?}", changes.modified);
        let modified = &changes.modified[0];
        assert_eq!(modified.path, key(&root, "notes.md"));
        assert_eq!(modified.sha256, sha256_digest(b"second"));
        assert_eq!(modified.bytes, 6);
        assert_eq!(
            modified.previous_sha256.as_deref(),
            Some(sha256_digest(b"first").as_str()),
            "the old digest must survive the case-only rename"
        );
        assert_eq!(modified.previous_bytes, Some(5));
        assert!(changes.complete);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[cfg(windows)]
    #[test]
    fn a_case_only_rename_with_unchanged_content_is_still_a_delivery_change() {
        let root = temp_dir("case-rename-same-bytes");
        write(&root.join("site").join("Index.html"), b"<html>same</html>");
        let before = scan_of(&root, ScanLimits::default());
        let temp = root.join("site").join("tmp-entry.html");
        std::fs::rename(root.join("site").join("Index.html"), &temp).expect("rename away");
        std::fs::rename(&temp, root.join("site").join("index.html")).expect("rename case");
        let after = scan_of(&root, ScanLimits::default());
        let changes = changes("exec.run", "operation:o1", &before, &after);

        assert_eq!(changes.added.len(), 0, "{:?}", changes.added);
        assert_eq!(changes.removed.len(), 0, "{:?}", changes.removed);
        assert_eq!(
            changes.modified.len(),
            1,
            "a Windows case-only rename is a real path change even with identical bytes: {:?}",
            changes.modified
        );
        let modified = &changes.modified[0];
        assert_eq!(modified.path, key(&root, "site/index.html"));
        assert_eq!(modified.sha256, sha256_digest(b"<html>same</html>"));
        assert_eq!(
            modified.previous_sha256.as_deref(),
            Some(modified.sha256.as_str())
        );
        assert_eq!(modified.previous_bytes, Some(modified.bytes));
        assert!(changes.complete);
        assert!(changes.changed() > 0);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_truncated_scan_never_claims_the_tree_was_unchanged() {
        let root = temp_dir("truncated-claim");
        for index in 0..4 {
            write(&root.join(format!("file{index}.txt")), b"x");
        }
        let limits = ScanLimits {
            max_files: 1,
            ..ScanLimits::default()
        };
        let before = scan_of(&root, limits);
        let after = scan_of(&root, limits);
        let changes = changes("exec.run", "operation:o1", &before, &after);
        assert!(
            !changes.complete,
            "a cut-short walk cannot claim completeness"
        );
        assert!(changes.added.is_empty());
        assert!(
            changes
                .refused
                .iter()
                .any(|entry| entry.reason == WorkspaceScanRefusal::LimitReached),
            "{:?}",
            changes.refused
        );
    }
}
