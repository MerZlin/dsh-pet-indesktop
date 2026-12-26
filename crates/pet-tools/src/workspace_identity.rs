//! A workspace's identity for goal evidence, over the walker the search tools already use.
//!
//! The old goal digest walked the tree itself: it read every file to hash it, and a single
//! symlink made the whole workspace unusable ("cannot follow symbolic links"). That made a
//! real repository with a `target/` directory or a `.venv` unusable as a goal workspace,
//! and it paid for the whole tree before and after every turn.
//!
//! This walk is the project's own: the same ignore files (`.gitignore`, `.ignore`,
//! `.rgignore`) and the same hard exclusion table (`.git`, `target`, `node_modules`, …) as
//! `fs.search` / `fs.glob`. The result is bounded in two stated ways:
//!
//! * the traversal stops after [`FILE_LIMIT`] regular files and says so (`truncated`);
//! * content is read only for files up to [`MAX_HASHED_FILE_BYTES`] and only until
//!   [`CONTENT_HASH_BUDGET_BYTES`] has been read; every other file contributes its size and
//!   modification time.
//!
//! There is deliberately **no time bound**. A deadline would make the digest depend on
//! scheduling: two walks of one unchanged tree could hash different prefixes and report a
//! change that never happened. The bounds above are deterministic, and both are recorded in
//! the digest document, so a caller can state what the number covers.
//!
//! A normal edit changes the modification time, so metadata alone already notices it; the
//! bounded content hash is what also catches a same-size rewrite that preserved the
//! timestamp, which is exactly the case a metadata-only digest would silently miss.
//! Symlinks are never followed. Their names and targets are part of the digest (the target
//! is read as text, not traversed), so adding, removing or retargeting one is a change.
//! Windows junctions are the same fact in another form: this toolchain reports them as
//! symlinks, so `follow_links(false)` refuses to descend and the walk records the junction's
//! own path and target. The one form still outside this digest is a reparse point that a
//! toolchain reports as a *directory*: it is pruned (never followed) rather than recorded.

use std::collections::BTreeMap;
use std::path::Path;
use std::time::UNIX_EPOCH;

use pet_kernel::canonical::{canonicalize, sha256_digest};
use pet_kernel::CancelToken;
use serde_json::json;

/// The walker's own file bound. Files beyond it are reported as `truncated`, not hidden.
pub const FILE_LIMIT: usize = 100_000;
/// A file larger than this contributes only its metadata, never a content read.
pub const MAX_HASHED_FILE_BYTES: u64 = 1024 * 1024;
/// The total number of bytes this digest may read from file contents in one call.
pub const CONTENT_HASH_BUDGET_BYTES: u64 = 4 * 1024 * 1024;

/// What one workspace digest measured, beside the digest itself.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WorkspaceDigest {
    pub digest: String,
    /// A stable projection of the tree's **content** only: paths, sizes and content digests for
    /// the files whose bytes were hashed, and paths and sizes for the rest. Modification times
    /// are deliberately absent, so touching or re-writing a file with the same bytes is not a
    /// change; this is the progress key a goal compares between turns.
    pub content_digest: String,
    /// Regular files the walker visited.
    pub files: usize,
    /// The bound this walk used; once `truncated`, the digest covers a prefix of that size.
    pub file_limit: usize,
    /// Links the walker refused to follow.
    pub symlinks: usize,
    /// True when the walker stopped at `file_limit`; changes beyond that point are not
    /// part of this digest.
    pub truncated: bool,
    /// Bytes actually read for content hashes, bounded by [`CONTENT_HASH_BUDGET_BYTES`].
    pub content_bytes: u64,
    /// Places the walker could not read (permission errors, disappearing entries). They are
    /// part of the digest, because a subtree nobody could read is not an empty subtree.
    pub unreadable: usize,
}

impl WorkspaceDigest {
    /// What this digest covers, in one sentence, when it covers less than the whole tree.
    ///
    /// The fact a caller has to state: a digest over a prefix is not the tree, so "fresh"
    /// must not quietly mean "fresh inside the first `file_limit` files". One implementation
    /// because two callers (a goal's turn and its resume gate) both put this on the record.
    pub fn scope_note(&self) -> Option<String> {
        self.truncated.then(|| {
            format!(
                "workspace digest is truncated at {} file(s): changes beyond that prefix are not \
                 covered by this evidence",
                self.file_limit
            )
        })
    }
}

/// Computes the workspace digest with the project's own file bound.
pub fn digest(root: &Path) -> Result<WorkspaceDigest, String> {
    digest_with_limit(root, FILE_LIMIT)
}

/// Computes the workspace digest over at most `limit` regular files.
///
/// The limit is a parameter rather than a constant so the bound is a stated fact a caller
/// (or a test) can narrow; [`digest`] is the same walk with [`FILE_LIMIT`]. A truncated walk
/// still answers, and `truncated` says that the answer covers a prefix.
pub fn digest_with_limit(root: &Path, limit: usize) -> Result<WorkspaceDigest, String> {
    let cancel = CancelToken::new();
    let walk = crate::walk::files(root, None, &cancel, limit);
    if let Some(reason) = walk.setup_error {
        return Err(format!(
            "workspace digest could not walk {root:?}: {reason}"
        ));
    }

    let mut entries: BTreeMap<String, String> = BTreeMap::new();
    let mut content_entries: BTreeMap<String, String> = BTreeMap::new();
    let mut remaining_content = CONTENT_HASH_BUDGET_BYTES;
    let mut content_bytes = 0u64;
    let mut files = 0usize;

    for path in &walk.files {
        let relative = relative(root, path);
        let metadata = match std::fs::symlink_metadata(path) {
            Ok(metadata) => metadata,
            Err(error) => {
                entries.insert(relative, format!("unreadable:{error}"));
                continue;
            }
        };
        // A link that appeared between the walker's decision and this stat is never
        // followed. A junction on Windows can look like a directory here; refusing it on
        // its reparse point is the safe reading.
        if metadata.file_type().is_symlink() || crate::walk::reparse_point(&metadata) {
            continue;
        }
        if !metadata.is_file() {
            continue;
        }
        files += 1;
        let size = metadata.len();
        let modified = metadata
            .modified()
            .ok()
            .and_then(|time| time.duration_since(UNIX_EPOCH).ok())
            .map(|duration| duration.as_nanos().to_string())
            .unwrap_or_else(|| "unknown".to_string());
        let mut fingerprint = format!("file:{size}:{modified}");
        let mut content_fingerprint = format!("file:{size}");
        if size <= MAX_HASHED_FILE_BYTES && size <= remaining_content {
            match std::fs::read(path) {
                Ok(bytes) => {
                    remaining_content = remaining_content.saturating_sub(bytes.len() as u64);
                    content_bytes = content_bytes.saturating_add(bytes.len() as u64);
                    let digest = sha256_digest(&bytes);
                    fingerprint.push_str(&format!(":sha256:{digest}"));
                    content_fingerprint.push_str(&format!(":sha256:{digest}"));
                }
                Err(error) => {
                    let reason = format!(":unreadable:{error}");
                    fingerprint.push_str(&reason);
                    content_fingerprint.push_str(&reason);
                }
            }
        }
        entries.insert(relative.clone(), fingerprint);
        content_entries.insert(relative, content_fingerprint);
    }

    let mut links: BTreeMap<String, String> = BTreeMap::new();
    for path in &walk.skipped_symlink_paths {
        let relative = relative(root, path);
        let target = std::fs::read_link(path)
            .map(|target| target.to_string_lossy().replace('\\', "/"))
            .unwrap_or_else(|error| format!("unreadable:{error}"));
        links.insert(relative, target);
    }

    let mut unreadable: BTreeMap<String, String> = BTreeMap::new();
    for (place, reason) in &walk.unreadable {
        unreadable.insert(place.clone(), reason.clone());
    }

    let document = json!({
        "version": 2,
        "files": entries,
        "symlinks": links,
        "unreadable": unreadable,
        "truncated": walk.hit_file_limit,
        "fileLimit": limit,
        "contentHashBudgetBytes": CONTENT_HASH_BUDGET_BYTES,
        "contentBytes": content_bytes,
    });
    let canonical = canonicalize(&document).map_err(|error| error.to_string())?;
    let content_document = json!({
        "version": 1,
        "files": content_entries,
        "symlinks": links,
        "unreadable": unreadable,
        "truncated": walk.hit_file_limit,
        "fileLimit": limit,
        "contentHashBudgetBytes": CONTENT_HASH_BUDGET_BYTES,
        "contentBytes": content_bytes,
    });
    let content_canonical = canonicalize(&content_document).map_err(|error| error.to_string())?;
    Ok(WorkspaceDigest {
        digest: sha256_digest(canonical.as_bytes()),
        content_digest: sha256_digest(content_canonical.as_bytes()),
        files,
        file_limit: limit,
        symlinks: walk.skipped_symlinks,
        truncated: walk.hit_file_limit,
        content_bytes,
        unreadable: walk.unreadable.len(),
    })
}

fn relative(root: &Path, path: &Path) -> String {
    path.strip_prefix(root)
        .map(|rest| rest.to_string_lossy().replace('\\', "/"))
        .unwrap_or_else(|_| path.to_string_lossy().replace('\\', "/"))
}
