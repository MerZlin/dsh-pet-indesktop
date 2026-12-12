//! Which files this session has actually read, and at which revision.
//!
//! A tool that rewrites text it has never seen is guessing: the "old" text may
//! not be there at all, or may be there twice. `fs.edit` and `doc.replace`
//! therefore refuse a target this session did not read first. The record also
//! carries the content digest observed at read time — that digest, not a fresh
//! one, is what the staleness check compares against, so a change made between
//! the read and the edit is caught instead of silently overwritten.
//!
//! The ledger is process-wide and keyed by `(session, branch, path)`: tools are
//! stateless values in this crate (`Tool` has no `&mut self`), and a session is
//! the unit the harness already scopes turns and approvals by.

use std::collections::BTreeMap;
use std::sync::{Mutex, OnceLock};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::ports::ToolContext;

/// One read, as it looked when the tool handed the bytes to the model.
#[derive(Clone, Debug)]
pub(crate) struct ReadRecord {
    /// Digest of the *whole* file at read time, even when the returned text was
    /// truncated: the revision describes the file, not the excerpt.
    pub revision: String,
    /// Whether the model only saw a prefix of the file.
    pub truncated: bool,
    pub read_at_ms: u128,
    text_read: Option<TextRead>,
}

/// Bounded so a long session cannot grow this without limit; the oldest record
/// is evicted first.
const MAX_ENTRIES: usize = 2048;

fn ledger() -> &'static Mutex<BTreeMap<String, ReadRecord>> {
    static LEDGER: OnceLock<Mutex<BTreeMap<String, ReadRecord>>> = OnceLock::new();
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

pub(crate) fn remember(ctx: &ToolContext, normalized: &str, content: &[u8], truncated: bool) {
    remember_revision(ctx, normalized, sha256_digest(content), truncated)
}

/// The same record, from a digest that was computed with a streaming pass instead of from
/// bytes held in memory.
pub(crate) fn remember_revision(
    ctx: &ToolContext,
    normalized: &str,
    revision: String,
    truncated: bool,
) {
    let record = ReadRecord {
        revision,
        truncated,
        read_at_ms: pet_kernel::time::now_epoch_millis(),
        text_read: None,
    };
    let mut map = match ledger().lock() {
        Ok(map) => map,
        Err(poisoned) => poisoned.into_inner(),
    };
    if map.len() >= MAX_ENTRIES {
        if let Some(oldest) = map
            .iter()
            .min_by_key(|(_, record)| record.read_at_ms)
            .map(|(key, _)| key.clone())
        {
            map.remove(&oldest);
        }
    }
    map.insert(key(ctx, normalized), record);
}

pub(crate) fn lookup(ctx: &ToolContext, normalized: &str) -> Option<ReadRecord> {
    let map = match ledger().lock() {
        Ok(map) => map,
        Err(poisoned) => poisoned.into_inner(),
    };
    map.get(&key(ctx, normalized)).cloned()
}

/// Rebinds the record after this session wrote the file, so a second edit of the
/// same file does not require a second read of content the tool itself produced.
pub(crate) fn rebind(ctx: &ToolContext, normalized: &str, content: &[u8]) {
    remember(ctx, normalized, content, false);
}

#[derive(Clone, Debug)]
struct TextRead {
    request: TextReadRequest,
    count: u64,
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
    let mut map = ledger()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    let key = key(ctx, normalized);
    let count = map
        .get(&key)
        .filter(|record| record.revision == revision)
        .and_then(|record| record.text_read.as_ref())
        .filter(|previous| previous.request == request)
        .map_or(1, |previous| previous.count.saturating_add(1));
    if !map.contains_key(&key) && map.len() >= MAX_ENTRIES {
        if let Some(oldest) = map
            .iter()
            .min_by_key(|(_, record)| record.read_at_ms)
            .map(|(key, _)| key.clone())
        {
            map.remove(&oldest);
        }
    }
    map.insert(
        key,
        ReadRecord {
            revision,
            truncated,
            read_at_ms: pet_kernel::time::now_epoch_millis(),
            text_read: Some(TextRead { request, count }),
        },
    );
    count
}
