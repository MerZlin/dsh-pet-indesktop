//! One traversal for every tool whose answer is "which files are under here".
//!
//! The walk itself is ripgrep's (`ignore`, the library `rg` runs), for the reason the
//! mechanism exists at all: a repository's real noise list is the ignore files it already
//! carries, and their precedence — `.rgignore` over `.ignore` over `.gitignore`, negation,
//! a rule belonging to the directory that holds it, a rule that may not re-include a file
//! under a directory it ignored — is a set of rules that is easy to get almost right.
//! Almost right is the failure mode that matters: a generated file that our hand-rolled
//! reader misses is a file the model reads as source and then edits.
//!
//! What this module owns, and what no caller may decide a second time:
//!
//! - **the hard exclusion table.** Version-control metadata, dependency and build trees and
//!   minified bundles are excluded *by the walker*, so those directories are never entered.
//!   Filtering them out of the list afterwards would have paid for the walk already.
//! - **symlinks are never followed**, and are counted rather than silently dropped: a link
//!   inside the workspace can point outside it.
//! - **an entry the walk could not read is recorded, not treated as absent.** The `ignore`
//!   crate hands its errors to the caller; the tempting shape — `let Ok(entry) = entry else
//!   { continue }` — turns "a subtree nobody could read" into "an empty subtree", and an
//!   empty answer is evidence the model acts on.
//! - **cancel and deadline are checked once per entry.** A check per directory is no check
//!   at all inside a directory that holds a hundred thousand files.
//!
//! `workspace_changes::scan` deliberately keeps its own loop: its question is "what changed
//! on disk", and a byte that changed inside an ignored build tree did change. Hiding it
//! there would be the same class of lie in the other direction.

use std::path::{Path, PathBuf};
use std::time::Instant;

use ignore::overrides::OverrideBuilder;
use ignore::WalkBuilder;

use pet_kernel::CancelToken;

/// Directories a search never wants and a walk never needs to pay for.
///
/// The first seven are the version-control and dependency storages `rg` itself excludes;
/// the rest are the build and environment trees this harness already excluded, kept because
/// losing them would make a search *worse* than it was before ignore files were read.
pub(crate) const HARD_EXCLUDED_DIRS: [&str; 12] = [
    ".git",
    ".svn",
    ".hg",
    ".bzr",
    ".jj",
    ".sl",
    "node_modules",
    "__pycache__",
    "build",
    "dist",
    "target",
    "venv",
];

/// Files a search never wants: minified bundles are one line of a million characters, and a
/// match inside one is unreadable as evidence.
pub(crate) const HARD_EXCLUDED_FILE_GLOBS: [&str; 1] = ["*.min.js"];

/// The ignore files this walk honours, in the order `ignore` gives them precedence.
pub(crate) const IGNORE_FILES: [&str; 3] = [".gitignore", ".ignore", ".rgignore"];

/// What a walk found, and whether it got to the end.
#[derive(Default)]
pub(crate) struct Walk {
    pub files: Vec<PathBuf>,
    pub skipped_symlinks: usize,
    /// The links the walk refused to follow. Their names and targets are part of a
    /// workspace's identity: a link that appears, disappears or changes target is a
    /// change, even though nothing behind it was read.
    pub skipped_symlink_paths: Vec<PathBuf>,
    pub timed_out: bool,
    pub cancelled: bool,
    /// The walk stopped because it already had `limit` files; later files exist and were
    /// not looked at.
    pub hit_file_limit: bool,
    /// Places the walk could not read, with the reason. A walk over a tree it could not read
    /// is not a complete list of that tree, so the answer names each one instead of
    /// continuing as if the subtree were empty.
    pub unreadable: Vec<(String, String)>,
    /// Ignore rules the root's own ignore files carry. Reported so an answer can say that
    /// files it never looked at exist by the project's own definition, not by our guess.
    pub ignore_rules: u64,
    /// How many of [`IGNORE_FILES`] exist at the root (the rules above come from them).
    pub ignore_sources: usize,
    /// The walker could not be configured at all. Not an empty tree: a tree nobody looked at.
    pub setup_error: Option<String>,
    /// How many entries the walk has taken in hand. The per-entry deadline and cancel checks
    /// are about this number, and it is what a test can watch.
    pub taken: usize,
}

impl Walk {
    fn stop(&mut self, timed_out: bool, cancelled: bool) {
        self.timed_out = timed_out;
        self.cancelled = cancelled;
    }
}

/// The observer a test installs on the walk.
#[cfg(test)]
type EntryHook = Box<dyn Fn(usize)>;

#[cfg(test)]
thread_local! {
    /// A test's one look inside the walk. Test-only, because in a shipped build nothing needs
    /// to watch the wire between "an entry arrived" and "the walk decided".
    static ENTRY_HOOK: std::cell::RefCell<Option<EntryHook>> =
        const { std::cell::RefCell::new(None) };
}

/// Install the per-entry observer used by the liveness test.
#[cfg(test)]
pub(crate) fn on_entry(hook: impl Fn(usize) + 'static) {
    ENTRY_HOOK.with(|cell| *cell.borrow_mut() = Some(Box::new(hook)));
}

#[cfg(test)]
fn note_entry(index: usize) {
    ENTRY_HOOK.with(|cell| {
        if let Some(hook) = cell.borrow().as_ref() {
            hook(index);
        }
    });
}

#[cfg(not(test))]
fn note_entry(_index: usize) {}

/// Walks `root`, honouring its ignore files and the hard exclusion table.
///
/// Entry names are sorted per directory, so two runs on the same tree answer identically.
pub(crate) fn files(
    root: &Path,
    deadline: Option<Instant>,
    cancel: &CancelToken,
    limit: usize,
) -> Walk {
    let mut found = Walk::default();
    (found.ignore_rules, found.ignore_sources) = count_ignore_rules(root);
    let walk = match builder(root) {
        Ok(walk) => walk,
        Err(reason) => {
            found.setup_error = Some(reason);
            return found;
        }
    };
    for result in walk {
        // Per entry, not per directory: one huge directory must not outlast its deadline.
        if cancel.is_cancelled() {
            found.stop(false, true);
            break;
        }
        if deadline
            .map(|limit| Instant::now() >= limit)
            .unwrap_or(false)
        {
            found.stop(true, false);
            break;
        }
        note_entry(found.taken);
        found.taken += 1;
        let entry = match result {
            Ok(entry) => entry,
            Err(error) => {
                let place = error_path(&error)
                    .map(|path| relative_to(root, path))
                    .unwrap_or_else(|| relative_to(root, root));
                found.unreadable.push((place, error.to_string()));
                continue;
            }
        };
        if entry.depth() == 0 {
            // The root is not a file under itself.
            continue;
        }
        let Some(kind) = entry.file_type() else {
            found.unreadable.push((
                relative_to(root, entry.path()),
                "the entry's type could not be read".to_string(),
            ));
            continue;
        };
        if kind.is_symlink() {
            found.skipped_symlinks += 1;
            found.skipped_symlink_paths.push(entry.into_path());
            continue;
        }
        if kind.is_dir() {
            continue;
        }
        if found.files.len() >= limit {
            found.hit_file_limit = true;
            break;
        }
        found.files.push(entry.into_path());
    }
    found
}

fn builder(root: &Path) -> Result<ignore::Walk, String> {
    let mut overrides = OverrideBuilder::new(root);
    for name in HARD_EXCLUDED_DIRS {
        // Both forms: the directory itself (which stops the descent) and everything under
        // it, so a path that names a child directly is excluded too.
        for pattern in [format!("!{name}"), format!("!{name}/**")] {
            overrides
                .add(&pattern)
                .map_err(|error| format!("the exclusion table could not be compiled: {error}"))?;
        }
    }
    for pattern in HARD_EXCLUDED_FILE_GLOBS {
        overrides
            .add(&format!("!{pattern}"))
            .map_err(|error| format!("the exclusion table could not be compiled: {error}"))?;
    }
    let overrides = overrides
        .build()
        .map_err(|error| format!("the exclusion table could not be compiled: {error}"))?;
    let mut walk = WalkBuilder::new(root);
    walk
        // A dot-file is a file: `.github/workflows/ci.yml` and `.eslintrc` are exactly what
        // a model is asked to read.
        .hidden(false)
        // A workspace need not be a git checkout to carry a `.gitignore`; requiring a
        // repository would silently ignore the file in every plain folder.
        .require_git(false)
        // The answer must be the same on every machine: a user's global git excludes are
        // their own business, not part of what a workspace contains.
        .git_global(false)
        // A rule belongs to the tree that carries it. An ignore file in a directory above
        // the workspace describes *that* directory, and a `*.log` rule there says nothing
        // about a log file the workspace itself holds — inheriting it made the file look
        // absent from `fs.glob`/`fs.search` while `fs.list` still showed it. The workspace's
        // own ignore files, and those in its subdirectories, are still honoured.
        .parents(false)
        .overrides(overrides)
        .add_custom_ignore_filename(".rgignore")
        .follow_links(false)
        // Windows junctions are reparse points, not symlinks: `follow_links(false)` alone
        // would descend into them, and a junction to an ancestor is an infinite walk.
        // The root is entered even when the caller named it through a junction: the
        // workspace is the tree the person pointed at, while a junction *inside* it is a
        // redirection the walk refuses to follow. On this toolchain a junction reports
        // `is_symlink()`, so the line below lets it through to the loop that records it —
        // the reparse check is the backstop for a reparse point that reports as a directory.
        .filter_entry(|entry| {
            entry.depth() == 0
                || entry.file_type().is_some_and(|kind| kind.is_symlink())
                || !is_reparse_point(entry.path())
        })
        .sort_by_file_name(|left, right| left.cmp(right));
    Ok(walk.build())
}

/// How many rules the root's own ignore files carry, and how many of those files exist.
///
/// Approximate in one stated way: an ignore file in a *subdirectory* is honoured by the walk
/// (it is the same library) but does not enter this count, because the count is derived from
/// the root's files rather than from the walk — `ignore` does not report what it skipped, and
/// asking it to would mean re-deciding its rules here. The number is never used to decide
/// anything; it is there so an answer can say "the project itself ignores files" instead of
/// implying the tree it walked is the whole tree.
fn count_ignore_rules(root: &Path) -> (u64, usize) {
    let mut builder = ignore::gitignore::GitignoreBuilder::new(root);
    let mut sources = 0usize;
    for name in IGNORE_FILES {
        let path = root.join(name);
        if path.is_file() {
            builder.add(path);
            sources += 1;
        }
    }
    match builder.build() {
        Ok(ignore) => (ignore.num_ignores() + ignore.num_whitelists(), sources),
        Err(_) => (0, sources),
    }
}

pub(crate) fn relative_to(root: &Path, path: &Path) -> String {
    path.strip_prefix(root)
        .map(|rest| rest.to_string_lossy().replace('\\', "/"))
        .unwrap_or_else(|_| path.to_string_lossy().replace('\\', "/"))
}

/// The place an error belongs to, when the walker knows it.
///
/// `ignore::Error` wraps its path in a `WithPath` layer and adds depth and line wrappers
/// around it; the place is read through those instead of through `to_string()`, because a
/// message that names a directory is what makes an unreadable subtree actionable.
/// A Windows junction or other reparse point. `follow_links(false)` covers symbolic
/// links; this covers the redirection form that looks like a directory.
///
/// One implementation for both readers: the walker asks about a path (it has no metadata
/// yet), the workspace digest asks about metadata it already holds.
fn is_reparse_point(path: &Path) -> bool {
    std::fs::symlink_metadata(path)
        .map(|metadata| reparse_point(&metadata))
        .unwrap_or(false)
}

pub(crate) fn reparse_point(metadata: &std::fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        metadata.file_attributes() & 0x400 != 0
    }
    #[cfg(not(windows))]
    {
        let _ = metadata;
        false
    }
}

fn error_path(error: &ignore::Error) -> Option<&Path> {
    match error {
        ignore::Error::WithPath { path, .. } => Some(path),
        ignore::Error::WithDepth { err, .. } => error_path(err),
        ignore::Error::WithLineNumber { err, .. } => error_path(err),
        ignore::Error::Partial(errors) => errors.iter().find_map(error_path),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_support::{temp_dir, write_file};

    fn seen(walk: &Walk, root: &Path) -> Vec<String> {
        walk.files
            .iter()
            .map(|path| relative_to(root, path))
            .collect()
    }

    /// The workspace is the tree the person pointed at. A `.gitignore` one directory above it
    /// belongs to that directory, not to this workspace: a `*.log` rule there must not delete a
    /// log file the workspace itself holds, or a search quietly answers "no such file".
    #[test]
    fn a_parent_directories_ignore_file_does_not_reach_into_the_workspace() {
        let parent = temp_dir("walk-parent-ignore");
        write_file(&parent.join(".gitignore"), "*.log\nlogs/\n");
        let root = parent.join("workspace");
        write_file(&root.join("notes/large.log"), "1500→RARE-FERN-613\n");
        write_file(&root.join("notes/extra.txt"), "note\n");
        write_file(&root.join("report.md"), "report\n");

        let walk = files(&root, None, &CancelToken::new(), 1_000);
        let paths = seen(&walk, &root);
        assert!(
            paths.contains(&"notes/large.log".to_string()),
            "an ancestor's *.log rule must not hide a workspace file: {paths:?}"
        );
        assert!(paths.contains(&"notes/extra.txt".to_string()), "{paths:?}");
        assert!(paths.contains(&"report.md".to_string()), "{paths:?}");
        let _ = std::fs::remove_dir_all(&parent);
    }

    /// The other half of the boundary: a rule the workspace itself carries is still the
    /// project's own definition of what it contains, and the walk keeps honouring it.
    #[test]
    fn the_workspaces_own_ignore_file_is_still_honoured() {
        let parent = temp_dir("walk-own-ignore");
        write_file(&parent.join(".gitignore"), "*.log\n");
        let root = parent.join("workspace");
        write_file(&root.join(".gitignore"), "secret.txt\n");
        write_file(&root.join("notes/large.log"), "kept\n");
        write_file(&root.join("secret.txt"), "hidden\n");
        write_file(&root.join("keep.txt"), "kept\n");

        let walk = files(&root, None, &CancelToken::new(), 1_000);
        let paths = seen(&walk, &root);
        assert!(paths.contains(&"notes/large.log".to_string()), "{paths:?}");
        assert!(paths.contains(&"keep.txt".to_string()), "{paths:?}");
        assert!(
            !paths.contains(&"secret.txt".to_string()),
            "the workspace's own .gitignore still applies: {paths:?}"
        );
        let _ = std::fs::remove_dir_all(&parent);
    }
}
