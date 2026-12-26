//! Which files this session has actually read (or successfully written), and at
//! which revision.
//!
//! A tool that rewrites text it has never seen is guessing: the "old" text may
//! not be there at all, or may be there twice. `fs.edit` and `doc.replace`
//! therefore refuse a target this session has no observation for: neither a read
//! nor, for the text tools, a successful write of the current content. The record also
//! carries the content digest observed at read time — that digest, not a fresh
//! one, is what the staleness check compares against, so a change made between
//! the read and the edit is caught instead of silently overwritten.
//!
//! Two facts share an entry and are deliberately independent:
//!
//! * [`FileObservation`] — the revision this session actually saw. It serves edit
//!   authorization and staleness checks and lives until a newer observation exists.
//! * [`ReadExposure`] — the last text read whose body was handed to the model. It exists
//!   only to collapse an identical repeat while that body is still the one the current
//!   context carries. A new turn, an actual compaction, or the removal of the body from
//!   the prompt projection drops this half alone; it must never erase the observation.
//!
//! The ledger is process-wide and keyed by `(session, branch, path)`: tools are
//! stateless values in this crate (`Tool` has no `&mut self`), and a session is
//! the unit the harness already scopes turns and approvals by. A restart restores the
//! observation half from durable history through [`restore_file_observations`]; the
//! exposure half stays process-local and is never recovered across processes.

use std::collections::BTreeMap;
use std::path::Path;
use std::sync::{Mutex, OnceLock};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::ports::ToolContext;

/// One observation of a file, at which revision.
#[derive(Clone, Debug)]
pub(crate) struct FileObservation {
    /// Digest of the *whole* file at read time, even when the returned text was
    /// truncated: the revision describes the file, not the excerpt.
    pub revision: String,
    /// Whether the read did not cover the whole file.
    pub truncated: bool,
    pub read_at_ms: u128,
}

/// The last text read whose body was delivered to the model.
#[derive(Clone, Debug)]
struct ReadExposure {
    request: TextReadRequest,
    count: u64,
    /// The turn whose context received the body. A different turn no longer guarantees
    /// that the body is visible, so suppression does not cross a turn boundary.
    turn_id: Option<String>,
}

#[derive(Clone, Debug, Default)]
struct LedgerEntry {
    observation: Option<FileObservation>,
    exposure: Option<ReadExposure>,
}

/// Bounded so a long session cannot grow this without limit; the oldest record
/// is evicted first.
const MAX_ENTRIES: usize = 2048;

fn ledger() -> &'static Mutex<BTreeMap<String, LedgerEntry>> {
    static LEDGER: OnceLock<Mutex<BTreeMap<String, LedgerEntry>>> = OnceLock::new();
    LEDGER.get_or_init(|| Mutex::new(BTreeMap::new()))
}

pub(crate) fn key(ctx: &ToolContext, normalized: &str) -> String {
    format!(
        "{}|{}|{}",
        ctx.identity.session_id,
        ctx.identity.branch_id,
        crate::path_identity::key(ctx, normalized)
    )
}

fn evict_if_needed(map: &mut BTreeMap<String, LedgerEntry>, incoming: &str) {
    if map.contains_key(incoming) || map.len() < MAX_ENTRIES {
        return;
    }
    if let Some(oldest) = map
        .iter()
        .min_by_key(|(_, entry)| {
            entry
                .observation
                .as_ref()
                .map_or(0, |observation| observation.read_at_ms)
        })
        .map(|(key, _)| key.clone())
    {
        map.remove(&oldest);
    }
}

pub(crate) fn remember(ctx: &ToolContext, normalized: &str, content: &[u8], truncated: bool) {
    remember_revision(ctx, normalized, sha256_digest(content), truncated)
}

/// The same record, from a digest that was computed with a streaming pass instead of from
/// bytes held in memory. A fresh observation also ends any repeat-read exposure, because
/// the content the model was shown before is no longer the current file state.
pub(crate) fn remember_revision(
    ctx: &ToolContext,
    normalized: &str,
    revision: String,
    truncated: bool,
) {
    let observation = FileObservation {
        revision,
        truncated,
        read_at_ms: pet_kernel::time::now_epoch_millis(),
    };
    let entry_key = key(ctx, normalized);
    let mut map = match ledger().lock() {
        Ok(map) => map,
        Err(poisoned) => poisoned.into_inner(),
    };
    evict_if_needed(&mut map, &entry_key);
    let entry = map.entry(entry_key).or_default();
    entry.observation = Some(observation);
    entry.exposure = None;
}

pub(crate) fn lookup(ctx: &ToolContext, normalized: &str) -> Option<FileObservation> {
    let map = match ledger().lock() {
        Ok(map) => map,
        Err(poisoned) => poisoned.into_inner(),
    };
    map.get(&key(ctx, normalized))
        .and_then(|entry| entry.observation.clone())
}

/// Rebinds the record after this session wrote the file, so a second edit of the
/// same file does not require a second read of content the tool itself produced.
pub(crate) fn rebind(ctx: &ToolContext, normalized: &str, content: &[u8]) {
    remember(ctx, normalized, content, false);
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct TextReadRequest {
    pub arguments_digest: String,
    pub limits: crate::ReadLimits,
}

pub(crate) fn remember_text_read(
    ctx: &ToolContext,
    normalized: &str,
    revision: String,
    truncated: bool,
    request: TextReadRequest,
) -> u64 {
    let turn_id = ctx.identity.turn_id.clone();
    let entry_key = key(ctx, normalized);
    let mut map = ledger()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    evict_if_needed(&mut map, &entry_key);
    let entry = map.entry(entry_key).or_default();
    let same_revision = entry
        .observation
        .as_ref()
        .is_some_and(|observation| observation.revision == revision);
    let can_suppress = same_revision
        && entry
            .exposure
            .as_ref()
            .is_some_and(|exposure| exposure.turn_id == turn_id && exposure.request == request);
    let count = if can_suppress {
        let exposure = entry
            .exposure
            .as_mut()
            .expect("can_suppress checked the exposure above");
        exposure.count = exposure.count.saturating_add(1);
        exposure.count
    } else {
        entry.exposure = Some(ReadExposure {
            request,
            count: 1,
            turn_id,
        });
        1
    };
    entry.observation = Some(FileObservation {
        revision,
        truncated,
        read_at_ms: pet_kernel::time::now_epoch_millis(),
    });
    count
}

/// An observation recovered from the session's durable tool history.
///
/// Only the observation half of the ledger is recovered: enough to authorize an edit and
/// reject a stale revision. Repeat-read suppression (the exposure and its count) is
/// process-local and deliberately not part of this type.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecoveredFileObservation {
    pub normalized_path: String,
    pub revision: String,
    pub truncated: bool,
}

/// Installs observations recovered from durable history without touching repeat-read
/// exposure.
///
/// A path that already has a process-local observation keeps it: that record came from a
/// tool execution in this process and is at least as new as the history being recovered at
/// turn start. This never creates or clears an exposure, so a recovered observation does not
/// suppress the body of a later read, and a later read's live exposure still works normally.
pub fn restore_file_observations(
    session_id: &str,
    branch_id: &str,
    workspace_root: &Path,
    observations: &[RecoveredFileObservation],
) {
    if observations.is_empty() {
        return;
    }
    let mut map = ledger()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    for observation in observations {
        let entry_key = format!(
            "{}|{}|{}",
            session_id,
            branch_id,
            crate::path_identity::key_with_root(workspace_root, &observation.normalized_path)
        );
        if map
            .get(&entry_key)
            .is_some_and(|entry| entry.observation.is_some())
        {
            continue;
        }
        evict_if_needed(&mut map, &entry_key);
        let entry = map.entry(entry_key).or_default();
        entry.observation = Some(FileObservation {
            revision: observation.revision.clone(),
            truncated: observation.truncated,
            read_at_ms: pet_kernel::time::now_epoch_millis(),
        });
    }
}

/// Drops repeat-read suppression for one session and branch, keeping every observed
/// revision for edit authorization and staleness checks.
///
/// Called when the context no longer guarantees that a previously delivered body is
/// visible to the model: a compaction cut folded tool results behind a summary, or a
/// projection removed the body. The next read of an affected file returns its text again.
pub fn invalidate_read_exposure(session_id: &str, branch_id: &str) {
    let prefix = format!("{session_id}|{branch_id}|");
    let mut map = ledger()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    for (entry_key, entry) in map.iter_mut() {
        if entry_key.starts_with(&prefix) {
            entry.exposure = None;
        }
    }
}

/// Drops repeat-read suppression for one path only, keeping its observed revision and the
/// exposures of every other path intact.
pub fn invalidate_read_exposure_at(ctx: &ToolContext, normalized: &str) {
    let entry_key = key(ctx, normalized);
    let mut map = ledger()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    if let Some(entry) = map.get_mut(&entry_key) {
        entry.exposure = None;
    }
}

/// Clears this session's process-local ledger entries. Test-only: the real restart path is
/// a new process with an empty map, which cannot be produced inside one test binary.
#[doc(hidden)]
pub fn forget_session_for_tests(session_id: &str) {
    let prefix = format!("{session_id}|");
    let mut map = ledger()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    map.retain(|entry_key, _| !entry_key.starts_with(&prefix));
}
