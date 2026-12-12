//! Memory rows: the persistent authority for what the assistant may remember.
//!
//! ## Why this is its own table and not part of the event log
//!
//! A remembered line is not a turn. It outlives every turn, it is edited directly by
//! the user, and it must survive retention: "the events of last month were pruned"
//! is not a reason to have forgotten what the user told us about their project. So
//! memory gets its own three tables, its own revision numbering and its own change
//! ledger — and shares the two things that must not be duplicated: the **single
//! writer thread** and the **one transaction per mutation** (see `Store::memory_*`).
//!
//! ## The rules this module enforces (design §15.2)
//!
//! * **Scope is data, not a suggestion.** A query answers with `user` rows plus the
//!   rows of the workspace / persona / session the caller *named*. Naming nothing
//!   means "no workspace", not "all workspaces" — a project fact never leaks into
//!   another project by being un-filtered.
//! * **A persona line is not a user fact.** Promotion into the shared `user` profile
//!   requires the user's own act (`ExplicitUser` / `LegacyImport` with the user's
//!   confirmation); an `Extracted` line pointed at `user` is refused.
//! * **Credentials and authorization claims never reach a row.** The gates live in
//!   `pet_kernel::memory` and run before anything is written, so a refusal is zero
//!   bytes, and the refusal names the pattern and never the value.
//! * **Contradictions stand side by side.** Two different values for the same
//!   subject/predicate both stay `active` and share a deterministic conflict group;
//!   nothing adjudicates between them automatically.
//! * **The file is the live authority for a project fact.** A stored workspace fact
//!   carries the digest it was observed from; a later observation that disagrees
//!   marks it `stale` (待复核) without rewriting the text or deleting the row.
//! * **A retry is not a second write.** Each mutation records a request digest under
//!   its `mutationId`; the same id with the same request replays the recorded
//!   outcome, and the same id with different content is a caller bug, not a save.
//!
//! Additive, like the import / retention / configuration tables: an older build that
//! never reads these tables ignores them, and no existing row or column changes
//! meaning, so `format_version` does not move.

use rusqlite::{Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use pet_kernel::canonical::{payload_digest, sha256_digest};
use pet_kernel::time::now_rfc3339_millis;

use crate::error::{classify_sqlite, StoreError};

// The vocabulary is shared with the gates and with `pet-rpc`; re-exporting it here is
// what lets a caller say `pet_store::memory::MemoryScope` instead of reaching across
// two crates for one name.
pub use pet_kernel::memory::*;

pub const SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS memory_entries (
    id               TEXT PRIMARY KEY,
    user_profile_id  TEXT NOT NULL,
    scope            TEXT NOT NULL,
    scope_id         TEXT NOT NULL,
    kind             TEXT NOT NULL,
    text             TEXT NOT NULL,
    normalized_hash  TEXT NOT NULL,
    subject_key      TEXT,
    predicate_key    TEXT,
    valid_from       TEXT,
    valid_until      TEXT,
    origin           TEXT NOT NULL,
    source_refs      TEXT NOT NULL,
    revision         INTEGER NOT NULL,
    status           TEXT NOT NULL,
    supersedes_id    TEXT,
    conflict_group_id TEXT,
    pinned           INTEGER NOT NULL DEFAULT 0,
    review           TEXT NOT NULL DEFAULT 'fresh',
    review_reason    TEXT,
    observed_at      TEXT,
    source_digest    TEXT,
    source_path      TEXT,
    import_key       TEXT,
    legacy_hits      INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    archived_at      TEXT,
    retain_until     TEXT
);

-- One live row per (profile, scope, scopeId, kind, normalised text). Archived rows
-- are outside the index so a forgotten line can be remembered again.
CREATE UNIQUE INDEX IF NOT EXISTS memory_live_text
    ON memory_entries (user_profile_id, scope, scope_id, kind, normalized_hash)
    WHERE status IN ('active', 'conflicted');

CREATE INDEX IF NOT EXISTS memory_scope
    ON memory_entries (user_profile_id, scope, scope_id, status);

CREATE UNIQUE INDEX IF NOT EXISTS memory_import_key
    ON memory_entries (import_key) WHERE import_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS memory_changes (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id       TEXT NOT NULL,
    user_profile_id TEXT NOT NULL,
    mutation_id    TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    operation      TEXT NOT NULL,
    revision       INTEGER NOT NULL,
    status_after   TEXT NOT NULL,
    review_after   TEXT NOT NULL,
    recorded_at    TEXT NOT NULL,
    detail         TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS memory_changes_mutation
    ON memory_changes (mutation_id);

CREATE INDEX IF NOT EXISTS memory_changes_entry
    ON memory_changes (entry_id, seq);

CREATE TABLE IF NOT EXISTS memory_imports (
    batch_id         TEXT PRIMARY KEY,
    user_profile_id  TEXT NOT NULL,
    source_namespace TEXT NOT NULL,
    source_digest    TEXT NOT NULL,
    import_version   TEXT NOT NULL,
    imported         INTEGER NOT NULL,
    merged           INTEGER NOT NULL,
    skipped          INTEGER NOT NULL,
    diagnostics      TEXT NOT NULL,
    recorded_at      TEXT NOT NULL
);
"#;

/// 30 days, the recycle bin's window for a forgotten line.
pub const RETAIN_DAYS: i64 = 30;

/// One place a remembered line came from.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SourceRef {
    /// Who produced it (`chat`, `harness`, `chat-memory` for an import, …).
    pub engine: String,
    pub session_id: Option<String>,
    pub turn_id: Option<String>,
    pub event_id: Option<String>,
    pub file_id: Option<String>,
    pub source_digest: Option<String>,
    pub observed_at: Option<String>,
}

impl SourceRef {
    pub fn engine(engine: &str) -> SourceRef {
        SourceRef {
            engine: engine.to_string(),
            session_id: None,
            turn_id: None,
            event_id: None,
            file_id: None,
            source_digest: None,
            observed_at: None,
        }
    }
}

/// A persisted line.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MemoryEntry {
    pub id: String,
    pub user_profile_id: String,
    pub scope: MemoryScope,
    pub scope_id: String,
    pub kind: MemoryKind,
    pub text: String,
    pub normalized_hash: String,
    pub subject_key: Option<String>,
    pub predicate_key: Option<String>,
    pub valid_from: Option<String>,
    pub valid_until: Option<String>,
    pub origin: MemoryOrigin,
    pub source_refs: Vec<SourceRef>,
    pub revision: u64,
    pub status: MemoryStatus,
    pub supersedes_id: Option<String>,
    pub conflict_group_id: Option<String>,
    pub pinned: bool,
    pub review: ReviewState,
    pub review_reason: Option<String>,
    pub observed_at: Option<String>,
    pub source_digest: Option<String>,
    pub source_path: Option<String>,
    pub import_key: Option<String>,
    pub legacy_hits: u64,
    pub created_at: String,
    pub updated_at: String,
    pub archived_at: Option<String>,
    pub retain_until: Option<String>,
}

/// What a caller wants stored. The host fills `scope`/`scope_id`; the model cannot.
#[derive(Clone, Debug, PartialEq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MemoryDraft {
    pub scope: MemoryScope,
    pub scope_id: String,
    pub kind: MemoryKind,
    pub text: String,
    pub origin: MemoryOrigin,
    #[serde(default)]
    pub source_refs: Vec<SourceRef>,
    #[serde(default)]
    pub subject_key: Option<String>,
    #[serde(default)]
    pub predicate_key: Option<String>,
    #[serde(default)]
    pub valid_from: Option<String>,
    #[serde(default)]
    pub valid_until: Option<String>,
    #[serde(default)]
    pub pinned: bool,
    #[serde(default)]
    pub observed_at: Option<String>,
    #[serde(default)]
    pub source_digest: Option<String>,
    #[serde(default)]
    pub source_path: Option<String>,
}

/// What to do to the store.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MemoryOperation {
    /// Remember something. Dedupes by normalised text inside the scope; a new value
    /// for the same subject/predicate joins a conflict group instead of replacing it.
    Add,
    /// Replace the text of one entry (a correction by the user).
    Revise { entry_id: String },
    /// Take it out of the recall set but keep it (the recycle bin).
    Archive { entry_id: String },
    /// Put an archived entry back.
    Restore { entry_id: String },
    /// The user said "forget this": archive + a 30-day `retainUntil`.
    Forget { entry_id: String },
    /// The user said "delete this for good": the text is cleared, the tombstone stays.
    Purge { entry_id: String },
}

impl MemoryOperation {
    pub fn as_str(&self) -> &'static str {
        match self {
            MemoryOperation::Add => "add",
            MemoryOperation::Revise { .. } => "revise",
            MemoryOperation::Archive { .. } => "archive",
            MemoryOperation::Restore { .. } => "restore",
            MemoryOperation::Forget { .. } => "forget",
            MemoryOperation::Purge { .. } => "purge",
        }
    }

    pub fn entry_id(&self) -> Option<&str> {
        match self {
            MemoryOperation::Add => None,
            MemoryOperation::Revise { entry_id }
            | MemoryOperation::Archive { entry_id }
            | MemoryOperation::Restore { entry_id }
            | MemoryOperation::Forget { entry_id }
            | MemoryOperation::Purge { entry_id } => Some(entry_id),
        }
    }
}

/// One mutation, as the caller asked for it.
#[derive(Clone, Debug, PartialEq)]
pub struct MemoryMutation {
    pub mutation_id: String,
    pub user_profile_id: String,
    /// The entry revision the caller read. `Some` is a compare-and-swap; `None` is
    /// "I did not read it" (only `Add` accepts that).
    pub expected_revision: Option<u64>,
    pub operation: MemoryOperation,
    pub draft: Option<MemoryDraft>,
}

/// What one mutation produced.
#[derive(Clone, Debug, PartialEq)]
pub enum MemoryMutationOutcome {
    /// This call wrote the row.
    Applied(MemoryEntry),
    /// This call recognised the same text in the same scope: the row was refreshed,
    /// not duplicated.
    Merged {
        entry: MemoryEntry,
        added_source: bool,
    },
    /// This mutation id already committed with this request; nothing was written now.
    Replayed { entry: MemoryEntry },
    /// Somebody else moved the entry first (or it is gone). Nothing was written.
    Conflict {
        current_revision: u64,
        entry: Option<MemoryEntry>,
    },
    /// The authority refused the write. Zero rows, zero bytes.
    Refused {
        reason: MemoryRefusal,
        detail: String,
    },
}

/// One applied mutation, kept so a reader can explain how a row got here.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MemoryChangeRow {
    pub entry_id: String,
    pub mutation_id: String,
    pub operation: String,
    pub revision: u64,
    pub status_after: MemoryStatus,
    pub review_after: ReviewState,
    pub recorded_at: String,
    pub detail: Option<Value>,
}

/// A read request. The three optional selectors are the *only* way a non-user scope
/// becomes visible; leaving one `None` hides that scope rather than widening it.
#[derive(Clone, Debug, PartialEq)]
pub struct MemoryQuery {
    pub user_profile_id: String,
    pub scope: Option<MemoryScope>,
    pub workspace_id: Option<String>,
    pub persona_id: Option<String>,
    pub session_id: Option<String>,
    /// Case-insensitive substring. Absent means "everything visible in scope".
    pub text: Option<String>,
    pub limit: u32,
    pub include_archived: bool,
}

/// A bounded read result: the rows, and how many were cut.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MemoryQueryResult {
    pub entries: Vec<MemoryEntry>,
    pub truncated: u32,
    /// The scopes this query was allowed to see, so a caller can explain an empty
    /// answer ("I did not look at any workspace") instead of guessing.
    pub scopes: Vec<MemoryScope>,
    /// The marker that continues this answer, present exactly when `truncated > 0`.
    ///
    /// Opaque: the token is this store's business and a caller that parses one is
    /// relying on something that is not a contract. What *is* a contract is that
    /// following it continues the same answer; re-querying with a bigger `limit`
    /// instead is what made the panel unable to show a user all of their memory.
    #[serde(default)]
    pub next_cursor: Option<String>,
}

/// Where a page stopped, inside the filter set that produced it.
///
/// There is no public constructor: [`MemoryCursor::decode`] is the only way to get
/// one, and it is handed the request the marker is about to continue, so "the next
/// page of a different question" is not something a caller can ask for — by
/// accident or on purpose. A forged token can therefore only move a window inside
/// the caller's own filter set, never widen it.
#[derive(Clone, Debug, PartialEq)]
pub struct MemoryCursor {
    after: MemorySortKey,
}

const CURSOR_PREFIX: &str = "mem1.";
const CURSOR_VERSION: u32 = 1;

impl MemoryCursor {
    /// Reads one wire token and checks it against the request that wants to use it.
    pub fn decode(text: &str, request: &MemoryQuery) -> Result<MemoryCursor, MemoryCursorError> {
        let hex = text
            .strip_prefix(CURSOR_PREFIX)
            .ok_or(MemoryCursorError::NotAMarker)?;
        let bytes = from_hex(hex).ok_or(MemoryCursorError::NotAMarker)?;
        let payload: CursorPayload =
            serde_json::from_slice(&bytes).map_err(|_| MemoryCursorError::NotAMarker)?;
        if payload.version != CURSOR_VERSION {
            return Err(MemoryCursorError::UnsupportedVersion(payload.version));
        }
        if let Some(field) = payload.filter.difference(&MemoryFilter::of(request)) {
            return Err(MemoryCursorError::FilterMismatch(field));
        }
        Ok(MemoryCursor {
            after: payload.after,
        })
    }

    fn encode(&self, filter: &MemoryFilter) -> String {
        let payload = CursorPayload {
            version: CURSOR_VERSION,
            filter: filter.clone(),
            after: self.after.clone(),
        };
        // The payload is plain data (a version number, strings and flags), so this
        // cannot fail. If it ever did, an empty payload decodes as "not a marker" —
        // an explicit refusal that tells the caller to start over, which is what a
        // broken continuation should be, rather than a silently wrong page.
        let bytes = serde_json::to_vec(&payload).unwrap_or_default();
        format!("{CURSOR_PREFIX}{}", to_hex(&bytes))
    }
}

/// The payload behind an opaque marker.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct CursorPayload {
    version: u32,
    filter: MemoryFilter,
    after: MemorySortKey,
}

/// One row's position in the answer: the four fields the page order compares.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct MemorySortKey {
    pinned: bool,
    stale: bool,
    updated_at: String,
    id: String,
}

/// The total order the rows come back in, as one comparable value.
///
/// `!pinned` is how "pinned first" becomes an ascending key; `Reverse` is how
/// "newest first" does. Keeping both halves in one tuple is what stops the sort and
/// the cursor comparison from drifting into two orderings that disagree — which
/// would show up as a walk that silently drops or repeats a row.
type PageKey = (bool, bool, std::cmp::Reverse<String>, String);

impl MemorySortKey {
    fn of(entry: &MemoryEntry) -> MemorySortKey {
        MemorySortKey {
            pinned: entry.pinned,
            stale: entry.review == ReviewState::Stale,
            updated_at: entry.updated_at.clone(),
            id: entry.id.clone(),
        }
    }

    fn key(&self) -> PageKey {
        (
            !self.pinned,
            self.stale,
            std::cmp::Reverse(self.updated_at.clone()),
            self.id.clone(),
        )
    }
}

/// The filter set a marker is bound to.
///
/// Every field of the request that decides *which rows* the answer contains, and
/// nothing else: `limit` is deliberately absent, because asking for a different page
/// size on the next page is legitimate.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct MemoryFilter {
    profile: String,
    scope: Option<MemoryScope>,
    workspace_id: Option<String>,
    persona_id: Option<String>,
    session_id: Option<String>,
    text: Option<String>,
    include_archived: bool,
}

impl MemoryFilter {
    /// Destructured without `..` on purpose: a new field on `MemoryQuery` is a
    /// compile error here until somebody decides whether it moves the row set (then
    /// it belongs in the snapshot and in `difference`) or not (then it is `_`).
    fn of(request: &MemoryQuery) -> MemoryFilter {
        let MemoryQuery {
            user_profile_id,
            scope,
            workspace_id,
            persona_id,
            session_id,
            text,
            limit: _,
            include_archived,
        } = request;
        MemoryFilter {
            profile: user_profile_id.clone(),
            scope: *scope,
            workspace_id: workspace_id.clone(),
            persona_id: persona_id.clone(),
            session_id: session_id.clone(),
            text: text.clone(),
            include_archived: *include_archived,
        }
    }

    /// The first field that moved, named in the vocabulary the request uses, so the
    /// refusal can say what to change instead of "that cursor is bad".
    fn difference(&self, other: &MemoryFilter) -> Option<&'static str> {
        if self.profile != other.profile {
            Some("profile")
        } else if self.scope != other.scope {
            Some("scope")
        } else if self.workspace_id != other.workspace_id {
            Some("workspaceId")
        } else if self.persona_id != other.persona_id {
            Some("personaId")
        } else if self.session_id != other.session_id {
            Some("sessionId")
        } else if self.text != other.text {
            Some("text")
        } else if self.include_archived != other.include_archived {
            Some("includeArchived")
        } else {
            None
        }
    }
}

/// Why a marker cannot continue the page it was offered to.
#[derive(Clone, Debug, PartialEq)]
pub enum MemoryCursorError {
    /// Not a token this store minted (garbage, truncated in transit, or a client's
    /// own invention).
    NotAMarker,
    /// A token minted by a build that wrote a different payload shape.
    UnsupportedVersion(u32),
    /// A real token offered to a different filter set. The named field is the one
    /// that moved; continuing it would answer a question nobody asked.
    FilterMismatch(&'static str),
}

impl std::fmt::Display for MemoryCursorError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            MemoryCursorError::NotAMarker => write!(
                formatter,
                "cursor is not a memory page marker; re-query from the first page"
            ),
            MemoryCursorError::UnsupportedVersion(version) => write!(
                formatter,
                "cursor version {version} is not one this build wrote; re-query from the first page"
            ),
            MemoryCursorError::FilterMismatch(field) => write!(
                formatter,
                "cursor belongs to a different filter set ({field} changed); re-query from the first page"
            ),
        }
    }
}

impl std::error::Error for MemoryCursorError {}

fn to_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push(hex_digit(byte >> 4));
        out.push(hex_digit(byte & 0x0f));
    }
    out
}

fn hex_digit(nibble: u8) -> char {
    match nibble {
        0..=9 => char::from(b'0' + nibble),
        _ => char::from(b'a' + (nibble - 10)),
    }
}

fn from_hex(text: &str) -> Option<Vec<u8>> {
    if !text.len().is_multiple_of(2) {
        return None;
    }
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len() / 2);
    for pair in bytes.chunks(2) {
        out.push((hex_value(pair[0])? << 4) | hex_value(pair[1])?);
    }
    Some(out)
}

fn hex_value(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
    }
}

/// One file the workspace scanner looked at since a fact was recorded.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct FileObservationReport {
    pub marked: u32,
    pub entries: Vec<String>,
}

/// One line of a legacy import.
#[derive(Clone, Debug, PartialEq)]
pub struct MemoryImportEntry {
    pub legacy_id: String,
    pub draft: MemoryDraft,
    pub archived: bool,
    pub pinned: bool,
    pub hits: u64,
}

/// A legacy value the importer could not use, kept so the migration can show it.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MemoryImportDiagnostic {
    pub legacy_id: String,
    pub reason: String,
    pub detail: Value,
}

/// One import run: what it read, and what it refused to guess.
#[derive(Clone, Debug, PartialEq)]
pub struct MemoryImportBatch {
    pub batch_id: String,
    pub source_namespace: String,
    pub source_digest: String,
    pub import_version: String,
    pub entries: Vec<MemoryImportEntry>,
    pub diagnostics: Vec<MemoryImportDiagnostic>,
}

/// The durable receipt of one import run.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MemoryImportRow {
    pub batch_id: String,
    pub user_profile_id: String,
    pub source_namespace: String,
    pub source_digest: String,
    pub import_version: String,
    pub imported: u32,
    pub merged: u32,
    pub skipped: u32,
    pub diagnostics: Vec<MemoryImportDiagnostic>,
    pub recorded_at: String,
}

/// What one import run produced.
#[derive(Clone, Debug, PartialEq)]
pub enum MemoryImportOutcome {
    /// This call wrote rows.
    Applied {
        imported: u32,
        merged: u32,
        skipped: u32,
        receipt: MemoryImportRow,
    },
    /// This batch id already committed. A re-run adds nothing.
    Replayed { receipt: MemoryImportRow },
}

pub fn ensure_schema(connection: &Connection) -> Result<(), StoreError> {
    connection
        .execute_batch(SCHEMA_SQL)
        .map_err(|error| classify_sqlite(&error))
}

// ---------------------------------------------------------------------------
// Row encoding
// ---------------------------------------------------------------------------

const COLUMNS: &str = "id, user_profile_id, scope, scope_id, kind, text, normalized_hash, \
     subject_key, predicate_key, valid_from, valid_until, origin, source_refs, revision, \
     status, supersedes_id, conflict_group_id, pinned, review, review_reason, observed_at, \
     source_digest, source_path, import_key, legacy_hits, created_at, updated_at, \
     archived_at, retain_until";

struct RawEntry {
    id: String,
    user_profile_id: String,
    scope: String,
    scope_id: String,
    kind: String,
    text: String,
    normalized_hash: String,
    subject_key: Option<String>,
    predicate_key: Option<String>,
    valid_from: Option<String>,
    valid_until: Option<String>,
    origin: String,
    source_refs: String,
    revision: i64,
    status: String,
    supersedes_id: Option<String>,
    conflict_group_id: Option<String>,
    pinned: i64,
    review: String,
    review_reason: Option<String>,
    observed_at: Option<String>,
    source_digest: Option<String>,
    source_path: Option<String>,
    import_key: Option<String>,
    legacy_hits: i64,
    created_at: String,
    updated_at: String,
    archived_at: Option<String>,
    retain_until: Option<String>,
}

fn parse_scope(text: &str, id: &str) -> Result<MemoryScope, StoreError> {
    MemoryScope::parse(text).ok_or_else(|| {
        StoreError::IllegalState(format!("memory entry {id} records an unknown scope {text}"))
    })
}

fn parse_kind(text: &str, id: &str) -> Result<MemoryKind, StoreError> {
    MemoryKind::parse(text).ok_or_else(|| {
        StoreError::IllegalState(format!("memory entry {id} records an unknown kind {text}"))
    })
}

fn parse_origin(text: &str, id: &str) -> Result<MemoryOrigin, StoreError> {
    MemoryOrigin::parse(text).ok_or_else(|| {
        StoreError::IllegalState(format!(
            "memory entry {id} records an unknown origin {text}"
        ))
    })
}

fn parse_status(text: &str, id: &str) -> Result<MemoryStatus, StoreError> {
    MemoryStatus::parse(text).ok_or_else(|| {
        StoreError::IllegalState(format!(
            "memory entry {id} records an unknown status {text}"
        ))
    })
}

fn parse_review(text: &str, id: &str) -> Result<ReviewState, StoreError> {
    ReviewState::parse(text).ok_or_else(|| {
        StoreError::IllegalState(format!(
            "memory entry {id} records an unknown review state {text}"
        ))
    })
}

fn read_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<RawEntry> {
    Ok(RawEntry {
        id: row.get(0)?,
        user_profile_id: row.get(1)?,
        scope: row.get(2)?,
        scope_id: row.get(3)?,
        kind: row.get(4)?,
        text: row.get(5)?,
        normalized_hash: row.get(6)?,
        subject_key: row.get(7)?,
        predicate_key: row.get(8)?,
        valid_from: row.get(9)?,
        valid_until: row.get(10)?,
        origin: row.get(11)?,
        source_refs: row.get(12)?,
        revision: row.get(13)?,
        status: row.get(14)?,
        supersedes_id: row.get(15)?,
        conflict_group_id: row.get(16)?,
        pinned: row.get(17)?,
        review: row.get(18)?,
        review_reason: row.get(19)?,
        observed_at: row.get(20)?,
        source_digest: row.get(21)?,
        source_path: row.get(22)?,
        import_key: row.get(23)?,
        legacy_hits: row.get(24)?,
        created_at: row.get(25)?,
        updated_at: row.get(26)?,
        archived_at: row.get(27)?,
        retain_until: row.get(28)?,
    })
}

fn decode(raw: RawEntry) -> Result<MemoryEntry, StoreError> {
    let id = raw.id.clone();
    let source_refs: Vec<SourceRef> = serde_json::from_str(&raw.source_refs).map_err(|error| {
        StoreError::IllegalState(format!(
            "memory entry {id} has unreadable source refs: {error}"
        ))
    })?;
    Ok(MemoryEntry {
        scope: parse_scope(&raw.scope, &id)?,
        kind: parse_kind(&raw.kind, &id)?,
        origin: parse_origin(&raw.origin, &id)?,
        status: parse_status(&raw.status, &id)?,
        review: parse_review(&raw.review, &id)?,
        user_profile_id: raw.user_profile_id,
        scope_id: raw.scope_id,
        text: raw.text,
        normalized_hash: raw.normalized_hash,
        subject_key: raw.subject_key,
        predicate_key: raw.predicate_key,
        valid_from: raw.valid_from,
        valid_until: raw.valid_until,
        source_refs,
        revision: raw.revision as u64,
        supersedes_id: raw.supersedes_id,
        conflict_group_id: raw.conflict_group_id,
        pinned: raw.pinned != 0,
        review_reason: raw.review_reason,
        observed_at: raw.observed_at,
        source_digest: raw.source_digest,
        source_path: raw.source_path,
        import_key: raw.import_key,
        legacy_hits: raw.legacy_hits as u64,
        created_at: raw.created_at,
        updated_at: raw.updated_at,
        archived_at: raw.archived_at,
        retain_until: raw.retain_until,
        id,
    })
}

pub fn read_entry(
    connection: &Connection,
    user_profile_id: &str,
    entry_id: &str,
) -> Result<Option<MemoryEntry>, StoreError> {
    let sql =
        format!("SELECT {COLUMNS} FROM memory_entries WHERE id = ?1 AND user_profile_id = ?2");
    let row = connection
        .query_row(&sql, [entry_id, user_profile_id], read_row)
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    match row {
        Some(raw) => Ok(Some(decode(raw)?)),
        None => Ok(None),
    }
}

fn read_entry_any_owner(
    connection: &Connection,
    entry_id: &str,
) -> Result<Option<MemoryEntry>, StoreError> {
    let sql = format!("SELECT {COLUMNS} FROM memory_entries WHERE id = ?1");
    let row = connection
        .query_row(&sql, [entry_id], read_row)
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    match row {
        Some(raw) => Ok(Some(decode(raw)?)),
        None => Ok(None),
    }
}

fn find_live_by_text(
    connection: &Connection,
    user_profile_id: &str,
    draft: &MemoryDraft,
    normalized_hash: &str,
) -> Result<Option<MemoryEntry>, StoreError> {
    let sql = format!(
        "SELECT {COLUMNS} FROM memory_entries \
         WHERE user_profile_id = ?1 AND scope = ?2 AND scope_id = ?3 AND kind = ?4 \
           AND normalized_hash = ?5 AND status IN ('active', 'conflicted')"
    );
    let row = connection
        .query_row(
            &sql,
            rusqlite::params![
                user_profile_id,
                draft.scope.as_str(),
                draft.scope_id,
                draft.kind.as_str(),
                normalized_hash
            ],
            read_row,
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    match row {
        Some(raw) => Ok(Some(decode(raw)?)),
        None => Ok(None),
    }
}

// ---------------------------------------------------------------------------
// Gates
// ---------------------------------------------------------------------------

struct Admitted {
    text: String,
    normalized_hash: String,
}

/// The one place a write becomes admissible. Answers either the normalised content
/// or the refusal that keeps the row from existing.
fn admit(draft: &MemoryDraft) -> Result<Admitted, (MemoryRefusal, String)> {
    let normalized = normalize_memory_text(&draft.text);
    if normalized.is_empty() {
        return Err((MemoryRefusal::EmptyText, "the text is empty".to_string()));
    }
    if normalized.chars().count() > MAX_MEMORY_TEXT_CHARS {
        return Err((
            MemoryRefusal::TooLong,
            format!(
                "{} characters exceeds the {MAX_MEMORY_TEXT_CHARS} ceiling",
                normalized.chars().count()
            ),
        ));
    }
    if let Some(pattern) = credential_kind(&normalized) {
        return Err((
            MemoryRefusal::Credential,
            format!("credential pattern {pattern}"),
        ));
    }
    if let Some(pattern) = authorization_claim_kind(&normalized) {
        return Err((
            MemoryRefusal::AuthorizationClaim,
            format!("authorization claim pattern {pattern}"),
        ));
    }
    if draft.scope == MemoryScope::User
        && matches!(
            draft.origin,
            MemoryOrigin::Extracted | MemoryOrigin::ObservedTool
        )
    {
        return Err((
            MemoryRefusal::AutomaticPromotion,
            format!(
                "a {} line cannot land in the shared user profile without an explicit user act",
                draft.origin.as_str()
            ),
        ));
    }
    if draft.scope_id.trim().is_empty() {
        return Err((
            MemoryRefusal::ScopeNotOwned,
            "the scope needs an identity and got an empty one".to_string(),
        ));
    }
    Ok(Admitted {
        normalized_hash: pet_kernel::memory::memory_text_digest(&normalized),
        text: normalized,
    })
}

/// A deterministic conflict-group name, so two contradicting rows join the same group
/// without either of them having to be rewritten to point at the other.
fn conflict_group(user_profile_id: &str, draft: &MemoryDraft) -> Option<String> {
    let subject = draft.subject_key.as_deref()?;
    let predicate = draft.predicate_key.as_deref()?;
    let mut scope = String::new();
    for part in [
        user_profile_id,
        draft.scope.as_str(),
        draft.scope_id.as_str(),
        subject,
        predicate,
    ] {
        scope.push_str(part);
        scope.push(char::from(0x1f));
    }
    Some(format!("cg:{}", &sha256_digest(scope.as_bytes())[..16]))
}

fn new_entry_id(user_profile_id: &str, draft: &MemoryDraft, normalized_hash: &str) -> String {
    let mut material = String::new();
    for part in [
        user_profile_id,
        draft.scope.as_str(),
        draft.scope_id.as_str(),
        normalized_hash,
    ] {
        material.push_str(part);
        material.push(char::from(0x1f));
    }
    format!("mem:{}", &sha256_digest(material.as_bytes())[..24])
}

// ---------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------

fn request_digest(mutation: &MemoryMutation) -> Result<String, StoreError> {
    let mut draft = mutation
        .draft
        .as_ref()
        .map(|draft| {
            json!({
                "scope": draft.scope.as_str(),
                "scopeId": draft.scope_id,
                "kind": draft.kind.as_str(),
                "text": normalize_memory_text(&draft.text),
                "origin": draft.origin.as_str(),
                "subjectKey": draft.subject_key,
                "predicateKey": draft.predicate_key,
                "pinned": draft.pinned,
                "sourceDigest": draft.source_digest,
                "sourcePath": draft.source_path,
            })
        })
        .unwrap_or(Value::Null);
    if is_scheduled_mutation(&mutation.mutation_id) {
        if let Some(source) = mutation.draft.as_ref() {
            draft["text"] = json!(source.text);
            draft["sourceRefs"] = json!(source.source_refs);
            draft["observedAt"] = json!(source.observed_at);
            draft["validFrom"] = json!(source.valid_from);
            draft["validUntil"] = json!(source.valid_until);
        }
    }
    payload_digest(&json!({
        "userProfileId": mutation.user_profile_id,
        "expectedRevision": mutation.expected_revision,
        "operation": mutation.operation.as_str(),
        "entryId": mutation.operation.entry_id(),
        "draft": draft,
    }))
    .map_err(|error| StoreError::IllegalState(format!("cannot digest memory mutation: {error}")))
}

pub fn is_scheduled_mutation(id: &str) -> bool {
    id.strip_prefix("schedule-memory:").is_some_and(|value| {
        value.len() == 64
            && value
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    })
}

pub(crate) fn lookup_scheduled(
    connection: &Connection,
    request: &MemoryMutation,
) -> Result<Value, StoreError> {
    let Some(draft) = request.draft.as_ref() else {
        return Ok(json!({"outcome": "unknown"}));
    };
    let row = connection
        .query_row(
            "SELECT c.request_digest, c.entry_id, c.revision FROM memory_changes c
         JOIN memory_entries e ON e.id = c.entry_id
         WHERE c.mutation_id = ?1 AND c.user_profile_id = ?2 AND c.operation = 'add'
           AND e.user_profile_id = c.user_profile_id AND e.scope = 'workspace'
           AND e.scope_id = ?3 AND e.status != 'forgotten'",
            rusqlite::params![request.mutation_id, request.user_profile_id, draft.scope_id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, u64>(2)?,
                ))
            },
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(match row {
        Some((digest, id, revision)) if digest == request_digest(request)? => json!({
            "outcome": "replayed", "entryId": id, "revision": revision,
            "workspaceId": draft.scope_id,
        }),
        Some(_) => json!({"outcome": "conflict"}),
        None => json!({"outcome": "unknown"}),
    })
}

fn read_change(
    connection: &Connection,
    mutation_id: &str,
) -> Result<Option<MemoryChangeRow>, StoreError> {
    let row = connection
        .query_row(
            "SELECT entry_id, mutation_id, operation, revision, status_after, review_after, \
             recorded_at, detail FROM memory_changes WHERE mutation_id = ?1",
            [mutation_id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, i64>(3)?,
                    row.get::<_, String>(4)?,
                    row.get::<_, String>(5)?,
                    row.get::<_, String>(6)?,
                    row.get::<_, Option<String>>(7)?,
                ))
            },
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    let Some((
        entry_id,
        mutation_id,
        operation,
        revision,
        status_after,
        review_after,
        recorded_at,
        detail,
    )) = row
    else {
        return Ok(None);
    };
    Ok(Some(MemoryChangeRow {
        status_after: parse_status(&status_after, &entry_id)?,
        review_after: parse_review(&review_after, &entry_id)?,
        entry_id,
        mutation_id,
        operation,
        revision: revision as u64,
        recorded_at,
        detail: detail
            .as_deref()
            .and_then(|text| serde_json::from_str(text).ok()),
    }))
}

fn record_change(
    connection: &Connection,
    mutation: &MemoryMutation,
    digest: &str,
    entry: &MemoryEntry,
    detail: Value,
) -> Result<(), StoreError> {
    connection
        .execute(
            "INSERT INTO memory_changes (entry_id, user_profile_id, mutation_id, request_digest, \
             operation, revision, status_after, review_after, recorded_at, detail) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
            rusqlite::params![
                entry.id,
                mutation.user_profile_id,
                mutation.mutation_id,
                digest,
                mutation.operation.as_str(),
                entry.revision as i64,
                entry.status.as_str(),
                entry.review.as_str(),
                entry.updated_at,
                serde_json::to_string(&detail).unwrap_or_else(|_| "null".to_string())
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(())
}

fn insert_entry(connection: &Connection, entry: &MemoryEntry) -> Result<(), StoreError> {
    connection
        .execute(
            "INSERT INTO memory_entries (id, user_profile_id, scope, scope_id, kind, text, \
             normalized_hash, subject_key, predicate_key, valid_from, valid_until, origin, \
             source_refs, revision, status, supersedes_id, conflict_group_id, pinned, review, \
             review_reason, observed_at, source_digest, source_path, import_key, legacy_hits, \
             created_at, updated_at, archived_at, retain_until) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, \
             ?17, ?18, ?19, ?20, ?21, ?22, ?23, ?24, ?25, ?26, ?27, ?28, ?29)",
            rusqlite::params![
                entry.id,
                entry.user_profile_id,
                entry.scope.as_str(),
                entry.scope_id,
                entry.kind.as_str(),
                entry.text,
                entry.normalized_hash,
                entry.subject_key,
                entry.predicate_key,
                entry.valid_from,
                entry.valid_until,
                entry.origin.as_str(),
                serde_json::to_string(&entry.source_refs).map_err(|error| {
                    StoreError::IllegalState(format!("cannot encode source refs: {error}"))
                })?,
                entry.revision as i64,
                entry.status.as_str(),
                entry.supersedes_id,
                entry.conflict_group_id,
                if entry.pinned { 1i64 } else { 0i64 },
                entry.review.as_str(),
                entry.review_reason,
                entry.observed_at,
                entry.source_digest,
                entry.source_path,
                entry.import_key,
                entry.legacy_hits as i64,
                entry.created_at,
                entry.updated_at,
                entry.archived_at,
                entry.retain_until
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(())
}

fn write_entry(connection: &Connection, entry: &MemoryEntry) -> Result<(), StoreError> {
    connection
        .execute(
            "UPDATE memory_entries SET text = ?2, normalized_hash = ?3, subject_key = ?4, \
             predicate_key = ?5, valid_from = ?6, valid_until = ?7, origin = ?8, source_refs = ?9, \
             revision = ?10, status = ?11, supersedes_id = ?12, conflict_group_id = ?13, \
             pinned = ?14, review = ?15, review_reason = ?16, observed_at = ?17, \
             source_digest = ?18, source_path = ?19, legacy_hits = ?20, updated_at = ?21, \
             archived_at = ?22, retain_until = ?23 WHERE id = ?1",
            rusqlite::params![
                entry.id,
                entry.text,
                entry.normalized_hash,
                entry.subject_key,
                entry.predicate_key,
                entry.valid_from,
                entry.valid_until,
                entry.origin.as_str(),
                serde_json::to_string(&entry.source_refs).map_err(|error| {
                    StoreError::IllegalState(format!("cannot encode source refs: {error}"))
                })?,
                entry.revision as i64,
                entry.status.as_str(),
                entry.supersedes_id,
                entry.conflict_group_id,
                if entry.pinned { 1i64 } else { 0i64 },
                entry.review.as_str(),
                entry.review_reason,
                entry.observed_at,
                entry.source_digest,
                entry.source_path,
                entry.legacy_hits as i64,
                entry.updated_at,
                entry.archived_at,
                entry.retain_until
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(())
}

fn merge_sources(left: &[SourceRef], right: &[SourceRef]) -> (Vec<SourceRef>, bool) {
    let mut merged: Vec<SourceRef> = left.to_vec();
    let mut added = false;
    for candidate in right {
        if !merged.contains(candidate) {
            merged.push(candidate.clone());
            added = true;
        }
    }
    (merged, added)
}

/// Bind the scope id of a `user` draft to the profile that is writing it.
///
/// §16.2: `scopeId` is chosen by the **host**, never by the model. For the shared user
/// profile there is exactly one possible identity — the profile this store belongs to —
/// so the authority assigns it instead of trusting the caller. A caller that sends a
/// different `scopeId` for a user-scope draft did not "choose" anything: it either made
/// a mistake or tried to write into somebody else's profile, and both answers are the
/// same one (this profile's rows).
fn bind_user_scope(request: &mut MemoryMutation) {
    let user_profile_id = request.user_profile_id.clone();
    if let Some(draft) = request.draft.as_mut() {
        if draft.scope == MemoryScope::User {
            draft.scope_id = user_profile_id;
        }
    }
}

/// One mutation, in one transaction on the single writer.
pub fn apply_mutation(
    connection: &mut Connection,
    request: MemoryMutation,
) -> Result<MemoryMutationOutcome, StoreError> {
    apply_mutation_with_binding(connection, request, None)
}

pub(crate) fn apply_mutation_with_binding(
    connection: &mut Connection,
    mut request: MemoryMutation,
    binding: Option<(&str, &str)>,
) -> Result<MemoryMutationOutcome, StoreError> {
    bind_user_scope(&mut request);
    let digest = request_digest(&request)?;
    let transaction = connection
        .transaction()
        .map_err(|error| classify_sqlite(&error))?;

    if let Some((token, task)) = binding {
        let allowed = if let Some(draft) = request.draft.as_ref() {
            if let [source] = draft.source_refs.as_slice() {
                is_scheduled_mutation(&request.mutation_id)
                    && matches!(request.operation, MemoryOperation::Add)
                    && request.expected_revision.is_none()
                    && draft.scope == MemoryScope::Workspace
                    && draft.kind == MemoryKind::Fact
                    && crate::schedule_receipt::permits_memory(
                        &transaction,
                        &crate::schedule_receipt::MemoryPermit {
                            token,
                            task,
                            workspace: draft.scope_id.as_str(),
                            profile: request.user_profile_id.as_str(),
                            source,
                            text: draft.text.as_str(),
                            mutation_id: request.mutation_id.as_str(),
                        },
                    )?
            } else {
                false
            }
        } else {
            false
        };
        if !allowed {
            return Ok(MemoryMutationOutcome::Refused {
                reason: MemoryRefusal::ScopeNotOwned,
                detail: "the store has no matching scheduled task binding".into(),
            });
        }
    }
    // A retry is answered from the ledger *before* anything else: the same id with the
    // same request is a replay, and the same id with a different request is a bug.
    if let Some(change) = read_change(&transaction, &request.mutation_id)? {
        let stored: Option<String> = transaction
            .query_row(
                "SELECT request_digest FROM memory_changes WHERE mutation_id = ?1",
                [request.mutation_id.as_str()],
                |row| row.get::<_, String>(0),
            )
            .optional()
            .map_err(|error| classify_sqlite(&error))?;
        if stored.as_deref() != Some(digest.as_str()) {
            if is_scheduled_mutation(&request.mutation_id) {
                return Ok(MemoryMutationOutcome::Conflict {
                    current_revision: change.revision,
                    entry: None,
                });
            }
            return Err(StoreError::IllegalState(format!(
                "memory mutation {} was already committed with a different request; a retry must \
                 send the same operation and the same text",
                request.mutation_id
            )));
        }
        let entry = read_entry_any_owner(&transaction, &change.entry_id)?.ok_or_else(|| {
            StoreError::IllegalState(format!(
                "memory mutation {} is recorded but entry {} is gone",
                request.mutation_id, change.entry_id
            ))
        })?;
        return Ok(MemoryMutationOutcome::Replayed { entry });
    }

    if is_scheduled_mutation(&request.mutation_id) {
        let registered =
            if let (MemoryOperation::Add, Some(draft)) = (&request.operation, &request.draft) {
                draft.scope == MemoryScope::Workspace
                    && draft.kind == MemoryKind::Fact
                    && crate::config::read_document(&transaction, "harness.execution")?
                        .and_then(|record| record.document.get("workspaces").cloned())
                        .and_then(|rows| rows.as_array().cloned())
                        .is_some_and(|rows| {
                            rows.iter().any(|row| {
                                row["workspaceId"].as_str() == Some(draft.scope_id.as_str())
                                    && row["canonicalPath"]
                                        .as_str()
                                        .is_some_and(|path| std::path::Path::new(path).is_dir())
                            })
                        })
            } else {
                false
            };
        if !registered || request.expected_revision.is_some() {
            return Ok(MemoryMutationOutcome::Refused {
                reason: MemoryRefusal::ScopeNotOwned,
                detail: "the scheduled workspace is not registered".into(),
            });
        }
    }
    let now = now_rfc3339_millis();
    let outcome = match &request.operation {
        MemoryOperation::Add => {
            let Some(draft) = request.draft.as_ref() else {
                return Ok(MemoryMutationOutcome::Refused {
                    reason: MemoryRefusal::MissingDraft,
                    detail: "add needs a draft".to_string(),
                });
            };
            let admitted = match admit(draft) {
                Ok(admitted) => admitted,
                Err((reason, detail)) => {
                    return Ok(MemoryMutationOutcome::Refused { reason, detail });
                }
            };
            let existing = find_live_by_text(
                &transaction,
                &request.user_profile_id,
                draft,
                &admitted.normalized_hash,
            )?;
            if let Some(current) = existing {
                if let Some(expected) = request.expected_revision {
                    if expected != current.revision {
                        return Ok(MemoryMutationOutcome::Conflict {
                            current_revision: current.revision,
                            entry: Some(current),
                        });
                    }
                }
                let mut entry = current;
                let (sources, added) = merge_sources(&entry.source_refs, &draft.source_refs);
                entry.source_refs = sources;
                entry.pinned = entry.pinned || draft.pinned;
                entry.revision += 1;
                entry.updated_at = now.clone();
                write_entry(&transaction, &entry)?;
                record_change(
                    &transaction,
                    &request,
                    &digest,
                    &entry,
                    json!({"merged": true, "addedSource": added}),
                )?;
                MemoryMutationOutcome::Merged {
                    entry,
                    added_source: added,
                }
            } else {
                let mut entry = MemoryEntry {
                    id: new_entry_id(&request.user_profile_id, draft, &admitted.normalized_hash),
                    user_profile_id: request.user_profile_id.clone(),
                    scope: draft.scope,
                    scope_id: draft.scope_id.clone(),
                    kind: draft.kind,
                    text: admitted.text,
                    normalized_hash: admitted.normalized_hash.clone(),
                    subject_key: draft.subject_key.clone(),
                    predicate_key: draft.predicate_key.clone(),
                    valid_from: draft.valid_from.clone(),
                    valid_until: draft.valid_until.clone(),
                    origin: draft.origin,
                    source_refs: draft.source_refs.clone(),
                    revision: 1,
                    status: MemoryStatus::Active,
                    supersedes_id: None,
                    conflict_group_id: conflict_group(&request.user_profile_id, draft),
                    pinned: draft.pinned,
                    review: ReviewState::Fresh,
                    review_reason: None,
                    observed_at: draft.observed_at.clone(),
                    source_digest: draft.source_digest.clone(),
                    source_path: draft.source_path.clone(),
                    import_key: None,
                    legacy_hits: 0,
                    created_at: now.clone(),
                    updated_at: now.clone(),
                    archived_at: None,
                    retain_until: None,
                };
                // A contradicting value for the same subject/predicate joins the same
                // deterministic group; neither row is adjudicated.
                if entry.conflict_group_id.is_some() {
                    entry.status = MemoryStatus::Active;
                }
                insert_entry(&transaction, &entry)?;
                record_change(
                    &transaction,
                    &request,
                    &digest,
                    &entry,
                    json!({"created": true}),
                )?;
                MemoryMutationOutcome::Applied(entry)
            }
        }
        MemoryOperation::Revise { entry_id } => {
            let Some(draft) = request.draft.as_ref() else {
                return Ok(MemoryMutationOutcome::Refused {
                    reason: MemoryRefusal::MissingDraft,
                    detail: "revise needs a draft".to_string(),
                });
            };
            let Some(mut entry) = read_entry(&transaction, &request.user_profile_id, entry_id)?
            else {
                return Ok(MemoryMutationOutcome::Conflict {
                    current_revision: 0,
                    entry: None,
                });
            };
            if let Some(expected) = request.expected_revision {
                if expected != entry.revision {
                    return Ok(MemoryMutationOutcome::Conflict {
                        current_revision: entry.revision,
                        entry: Some(entry),
                    });
                }
            }
            let admitted = match admit(draft) {
                Ok(admitted) => admitted,
                Err((reason, detail)) => {
                    return Ok(MemoryMutationOutcome::Refused { reason, detail });
                }
            };
            entry.text = admitted.text;
            entry.normalized_hash = admitted.normalized_hash;
            entry.kind = draft.kind;
            entry.subject_key = draft.subject_key.clone();
            entry.predicate_key = draft.predicate_key.clone();
            entry.source_refs = draft.source_refs.clone();
            entry.pinned = draft.pinned || entry.pinned;
            entry.conflict_group_id = conflict_group(&request.user_profile_id, draft);
            entry.revision += 1;
            entry.updated_at = now.clone();
            // A correction is the user looking at it: the review flag clears.
            entry.review = ReviewState::Fresh;
            entry.review_reason = None;
            if let Some(digest_now) = draft.source_digest.clone() {
                entry.source_digest = Some(digest_now);
            }
            if let Some(path) = draft.source_path.clone() {
                entry.source_path = Some(path);
            }
            if let Some(observed) = draft.observed_at.clone() {
                entry.observed_at = Some(observed);
            }
            write_entry(&transaction, &entry)?;
            record_change(
                &transaction,
                &request,
                &digest,
                &entry,
                json!({"revised": true}),
            )?;
            MemoryMutationOutcome::Applied(entry)
        }
        MemoryOperation::Archive { entry_id }
        | MemoryOperation::Forget { entry_id }
        | MemoryOperation::Restore { entry_id }
        | MemoryOperation::Purge { entry_id } => {
            let Some(entry) = read_entry(&transaction, &request.user_profile_id, entry_id)? else {
                return Ok(MemoryMutationOutcome::Conflict {
                    current_revision: 0,
                    entry: None,
                });
            };
            if let Some(expected) = request.expected_revision {
                if expected != entry.revision {
                    return Ok(MemoryMutationOutcome::Conflict {
                        current_revision: entry.revision,
                        entry: Some(entry),
                    });
                }
            }
            let mut entry = entry;
            match &request.operation {
                MemoryOperation::Archive { .. } => {
                    entry.status = MemoryStatus::Archived;
                    entry.archived_at = Some(now.clone());
                }
                MemoryOperation::Forget { .. } => {
                    entry.status = MemoryStatus::Archived;
                    entry.archived_at = Some(now.clone());
                    entry.retain_until = Some(retain_until(&now));
                }
                MemoryOperation::Restore { .. } => {
                    entry.status = MemoryStatus::Active;
                    entry.archived_at = None;
                    entry.retain_until = None;
                }
                MemoryOperation::Purge { .. } => {
                    entry.status = MemoryStatus::Deleted;
                    // The tombstone keeps the id, the sources and the deletion time; the
                    // sentence itself is gone, which is what "delete for good" means.
                    entry.text = String::new();
                    entry.archived_at = Some(now.clone());
                    entry.retain_until = None;
                }
                _ => unreachable!("the match arm above is exhaustive"),
            }
            entry.revision += 1;
            entry.updated_at = now.clone();
            write_entry(&transaction, &entry)?;
            record_change(
                &transaction,
                &request,
                &digest,
                &entry,
                json!({"operation": request.operation.as_str()}),
            )?;
            MemoryMutationOutcome::Applied(entry)
        }
    };

    transaction
        .commit()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(outcome)
}

fn retain_until(now: &str) -> String {
    let millis = pet_kernel::time::parse_rfc3339_millis(now).unwrap_or(0);
    let later = millis + (RETAIN_DAYS as u128) * 24 * 60 * 60 * 1000;
    pet_kernel::time::format_rfc3339_millis(later)
}

// ---------------------------------------------------------------------------
// Reads
// ---------------------------------------------------------------------------

fn visible_scopes(query: &MemoryQuery) -> Vec<MemoryScope> {
    let mut scopes = Vec::new();
    let wanted = |scope: MemoryScope| query.scope.map(|only| only == scope).unwrap_or(true);
    if wanted(MemoryScope::User) {
        scopes.push(MemoryScope::User);
    }
    if wanted(MemoryScope::Workspace) && query.workspace_id.is_some() {
        scopes.push(MemoryScope::Workspace);
    }
    if wanted(MemoryScope::Persona) && query.persona_id.is_some() {
        scopes.push(MemoryScope::Persona);
    }
    if wanted(MemoryScope::Session) && query.session_id.is_some() {
        scopes.push(MemoryScope::Session);
    }
    scopes
}

fn scope_id_for(query: &MemoryQuery, scope: MemoryScope) -> Option<String> {
    match scope {
        MemoryScope::User => Some(query.user_profile_id.clone()),
        MemoryScope::Workspace => query.workspace_id.clone(),
        MemoryScope::Persona => query.persona_id.clone(),
        MemoryScope::Session => query.session_id.clone(),
    }
}

/// Read the rows the caller is allowed to see.
///
/// One page of them, and the count of what this page did not show: "there are five
/// facts" and "I showed you five facts" are different statements, so a bounded
/// answer says both.
pub fn query(
    connection: &Connection,
    request: &MemoryQuery,
) -> Result<MemoryQueryResult, StoreError> {
    query_page(connection, request, None)
}

/// Read one page, continuing after `cursor` when one is given.
///
/// The cursor is a *position* in this answer, not an offset into it: the rows after
/// it are found by comparing sort keys, so a row that was written or touched while
/// the caller was paging cannot make the next page repeat a row it already has. A
/// row whose position moves ahead of the marker (it got newer, or got pinned) is
/// not re-shown for the same reason — the caller saw it already.
pub fn query_page(
    connection: &Connection,
    request: &MemoryQuery,
    cursor: Option<&MemoryCursor>,
) -> Result<MemoryQueryResult, StoreError> {
    let scopes = visible_scopes(request);
    let limit = request.limit.max(1) as usize;
    let statuses: &[MemoryStatus] = if request.include_archived {
        &[
            MemoryStatus::Active,
            MemoryStatus::Conflicted,
            MemoryStatus::Archived,
        ]
    } else {
        &[MemoryStatus::Active, MemoryStatus::Conflicted]
    };
    let mut entries: Vec<MemoryEntry> = Vec::new();
    for scope in &scopes {
        let Some(scope_id) = scope_id_for(request, *scope) else {
            continue;
        };
        let sql = format!(
            "SELECT {COLUMNS} FROM memory_entries \
             WHERE user_profile_id = ?1 AND scope = ?2 AND scope_id = ?3 \
               AND status IN ({}) \
             ORDER BY pinned DESC, review ASC, updated_at DESC, id ASC",
            statuses
                .iter()
                .map(|status| format!("'{}'", status.as_str()))
                .collect::<Vec<_>>()
                .join(", ")
        );
        let mut statement = connection
            .prepare(&sql)
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![request.user_profile_id, scope.as_str(), scope_id],
                read_row,
            )
            .map_err(|error| classify_sqlite(&error))?;
        for row in rows {
            let raw = row.map_err(|error| classify_sqlite(&error))?;
            let entry = decode(raw)?;
            if let Some(needle) = request.text.as_deref() {
                if !needle.is_empty() && !entry.text.to_lowercase().contains(&needle.to_lowercase())
                {
                    continue;
                }
            }
            entries.push(entry);
        }
    }
    // Stable, explainable ordering across scopes: pinned, then fresh, then newest,
    // then id — the id is what makes two rows written in the same millisecond come
    // back in exactly one sequence instead of whichever order the sort happened to
    // produce.
    entries.sort_by_cached_key(|entry| MemorySortKey::of(entry).key());
    if let Some(cursor) = cursor {
        let floor = cursor.after.key();
        entries.retain(|entry| MemorySortKey::of(entry).key() > floor);
    }
    let truncated = entries.len().saturating_sub(limit) as u32;
    entries.truncate(limit);
    let next_cursor = if truncated > 0 {
        entries.last().map(|entry| {
            MemoryCursor {
                after: MemorySortKey::of(entry),
            }
            .encode(&MemoryFilter::of(request))
        })
    } else {
        None
    };
    Ok(MemoryQueryResult {
        entries,
        truncated,
        scopes,
        next_cursor,
    })
}

/// How a row got here, newest first.
pub fn changes(
    connection: &Connection,
    user_profile_id: &str,
    entry_id: &str,
) -> Result<Vec<MemoryChangeRow>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT entry_id, mutation_id, operation, revision, status_after, review_after, \
             recorded_at, detail FROM memory_changes \
             WHERE user_profile_id = ?1 AND entry_id = ?2 ORDER BY seq DESC",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([user_profile_id, entry_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, i64>(3)?,
                row.get::<_, String>(4)?,
                row.get::<_, String>(5)?,
                row.get::<_, String>(6)?,
                row.get::<_, Option<String>>(7)?,
            ))
        })
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for row in rows {
        let (
            entry_id,
            mutation_id,
            operation,
            revision,
            status_after,
            review_after,
            recorded_at,
            detail,
        ) = row.map_err(|error| classify_sqlite(&error))?;
        out.push(MemoryChangeRow {
            status_after: parse_status(&status_after, &entry_id)?,
            review_after: parse_review(&review_after, &entry_id)?,
            entry_id,
            mutation_id,
            operation,
            revision: revision as u64,
            recorded_at,
            detail: detail
                .as_deref()
                .and_then(|text| serde_json::from_str(text).ok()),
        });
    }
    Ok(out)
}

/// Mark workspace facts whose source file has moved on.
///
/// The rule, in words: for a fact in workspace W that recorded a file digest, if a
/// later observation of that file (same path, or the fact never recorded a path)
/// reports a different digest, the fact is `stale` — 待复核. Nothing is rewritten and
/// nothing is deleted: the file is the live authority, so the honest answer is "what
/// I was told no longer matches what is there", with the original observation time
/// kept so a reader can see *how old* the belief is.
pub fn observe_files(
    connection: &mut Connection,
    user_profile_id: &str,
    observations: &[FileObservation],
) -> Result<FileObservationReport, StoreError> {
    let transaction = connection
        .transaction()
        .map_err(|error| classify_sqlite(&error))?;
    let now = now_rfc3339_millis();
    let mut marked: Vec<String> = Vec::new();
    for observation in observations {
        let sql = format!(
            "SELECT {COLUMNS} FROM memory_entries \
             WHERE user_profile_id = ?1 AND scope = 'workspace' AND scope_id = ?2 \
               AND status IN ('active', 'conflicted') AND review = 'fresh' \
               AND source_digest IS NOT NULL AND source_digest <> ?3"
        );
        let mut statement = transaction
            .prepare(&sql)
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![
                    user_profile_id,
                    observation.workspace_id,
                    observation.digest
                ],
                read_row,
            )
            .map_err(|error| classify_sqlite(&error))?;
        let mut candidates: Vec<MemoryEntry> = Vec::new();
        for row in rows {
            let raw = row.map_err(|error| classify_sqlite(&error))?;
            candidates.push(decode(raw)?);
        }
        drop(statement);
        for mut entry in candidates {
            // A path the fact recorded must match the file that changed; a fact that
            // never recorded a path is compared by digest inside its workspace.
            if let Some(recorded) = entry.source_path.as_deref() {
                if recorded != observation.path {
                    continue;
                }
            }
            // Only an observation that is newer than the belief can invalidate it.
            if let Some(observed_at) = entry.observed_at.as_deref() {
                if observed_at > observation.observed_at.as_str() {
                    continue;
                }
            }
            entry.review = ReviewState::Stale;
            entry.review_reason = Some("source-changed".to_string());
            entry.revision += 1;
            entry.updated_at = now.clone();
            write_entry(&transaction, &entry)?;
            transaction
                .execute(
                    "INSERT INTO memory_changes (entry_id, user_profile_id, mutation_id, \
                     request_digest, operation, revision, status_after, review_after, \
                     recorded_at, detail) VALUES (?1, ?2, ?3, ?4, 'observe', ?5, ?6, ?7, ?8, ?9)",
                    rusqlite::params![
                        entry.id,
                        user_profile_id,
                        format!(
                            "observe:{}:{}",
                            entry.id,
                            &sha256_digest(observation.digest.as_bytes())[..8]
                        ),
                        sha256_digest(
                            format!("{}|{}|{}", entry.id, observation.path, observation.digest)
                                .as_bytes()
                        ),
                        entry.revision as i64,
                        entry.status.as_str(),
                        entry.review.as_str(),
                        now,
                        serde_json::to_string(&json!({
                            "path": observation.path,
                            "observedDigest": observation.digest,
                            "wasDigest": entry.source_digest,
                            "observedAt": observation.observed_at,
                        }))
                        .unwrap_or_else(|_| "null".to_string())
                    ],
                )
                .map_err(|error| classify_sqlite(&error))?;
            marked.push(entry.id);
        }
    }
    transaction
        .commit()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(FileObservationReport {
        marked: marked.len() as u32,
        entries: marked,
    })
}

// ---------------------------------------------------------------------------
// Import
// ---------------------------------------------------------------------------

fn read_import(
    connection: &Connection,
    batch_id: &str,
) -> Result<Option<MemoryImportRow>, StoreError> {
    let row = connection
        .query_row(
            "SELECT batch_id, user_profile_id, source_namespace, source_digest, import_version, \
             imported, merged, skipped, diagnostics, recorded_at \
             FROM memory_imports WHERE batch_id = ?1",
            [batch_id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, String>(4)?,
                    row.get::<_, i64>(5)?,
                    row.get::<_, i64>(6)?,
                    row.get::<_, i64>(7)?,
                    row.get::<_, String>(8)?,
                    row.get::<_, String>(9)?,
                ))
            },
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    let Some((
        batch_id,
        user_profile_id,
        source_namespace,
        source_digest,
        import_version,
        imported,
        merged,
        skipped,
        diagnostics,
        recorded_at,
    )) = row
    else {
        return Ok(None);
    };
    let diagnostics: Vec<MemoryImportDiagnostic> =
        serde_json::from_str(&diagnostics).unwrap_or_default();
    Ok(Some(MemoryImportRow {
        batch_id,
        user_profile_id,
        source_namespace,
        source_digest,
        import_version,
        imported: imported as u32,
        merged: merged as u32,
        skipped: skipped as u32,
        diagnostics,
        recorded_at,
    }))
}

/// `chat-memory:default/cat/memory.json` → `chat-memory`: the engine name an imported
/// row reports as its origin.
fn legacy_engine(source_namespace: &str) -> String {
    source_namespace
        .split(':')
        .next()
        .unwrap_or(source_namespace)
        .to_string()
}

/// One legacy import, in one transaction.
///
/// The three properties the migration plan needs:
///
/// * **Idempotent by `batchId`:** a re-run is answered from the receipt, so the number
///   of rows after ten runs equals the number after one.
/// * **Provenance survives:** every row keeps its legacy id as `importKey`, its source
///   namespace as `sourceRefs[0].engine`, its pinned/archived/hit count, and the import
///   version on the receipt.
/// * **A bad value is reported, not guessed:** a line refused by a gate, or a line the
///   caller could not read, lands in `diagnostics` with its legacy id and a reason —
///   never silently dropped, never silently repaired.
pub fn apply_import(
    connection: &mut Connection,
    user_profile_id: &str,
    request: MemoryImportBatch,
) -> Result<MemoryImportOutcome, StoreError> {
    let transaction = connection
        .transaction()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some(receipt) = read_import(&transaction, &request.batch_id)? {
        return Ok(MemoryImportOutcome::Replayed { receipt });
    }
    let now = now_rfc3339_millis();
    let mut diagnostics = request.diagnostics.clone();
    let mut imported = 0u32;
    let mut merged = 0u32;
    let mut skipped = 0u32;
    for item in &request.entries {
        let mut draft = item.draft.clone();
        draft.pinned = draft.pinned || item.pinned;
        // Provenance is the migration's whole point: the row has to be able to say
        // "this came from that legacy file, whose digest was this" after the JSON is
        // long gone. The namespace goes first so it is the obvious origin.
        let mut refs = vec![SourceRef {
            engine: legacy_engine(&request.source_namespace),
            session_id: None,
            turn_id: None,
            event_id: None,
            file_id: None,
            source_digest: Some(request.source_digest.clone()),
            observed_at: None,
        }];
        for existing in &draft.source_refs {
            if !refs.contains(existing) {
                refs.push(existing.clone());
            }
        }
        draft.source_refs = refs;
        let admitted = match admit(&draft) {
            Ok(admitted) => admitted,
            Err((reason, detail)) => {
                diagnostics.push(MemoryImportDiagnostic {
                    legacy_id: item.legacy_id.clone(),
                    reason: reason.as_str().to_string(),
                    detail: json!({"detail": detail}),
                });
                skipped += 1;
                continue;
            }
        };
        let import_key = format!(
            "{}#{}#{}",
            request.source_namespace, item.legacy_id, request.import_version
        );
        let already: Option<String> = transaction
            .query_row(
                "SELECT id FROM memory_entries WHERE import_key = ?1",
                [import_key.as_str()],
                |row| row.get::<_, String>(0),
            )
            .optional()
            .map_err(|error| classify_sqlite(&error))?;
        if already.is_some() {
            skipped += 1;
            continue;
        }
        let existing = find_live_by_text(
            &transaction,
            user_profile_id,
            &draft,
            &admitted.normalized_hash,
        )?;
        if let Some(mut entry) = existing {
            let (sources, _) = merge_sources(&entry.source_refs, &draft.source_refs);
            entry.source_refs = sources;
            entry.origin = MemoryOrigin::LegacyImport;
            entry.import_key = Some(import_key);
            entry.legacy_hits = item.hits;
            entry.pinned = entry.pinned || item.pinned;
            entry.revision += 1;
            entry.updated_at = now.clone();
            write_entry(&transaction, &entry)?;
            merged += 1;
            continue;
        }
        let entry = MemoryEntry {
            id: new_entry_id(user_profile_id, &draft, &admitted.normalized_hash),
            user_profile_id: user_profile_id.to_string(),
            scope: draft.scope,
            scope_id: draft.scope_id.clone(),
            kind: draft.kind,
            text: admitted.text,
            normalized_hash: admitted.normalized_hash.clone(),
            subject_key: draft.subject_key.clone(),
            predicate_key: draft.predicate_key.clone(),
            valid_from: draft.valid_from.clone(),
            valid_until: draft.valid_until.clone(),
            origin: MemoryOrigin::LegacyImport,
            source_refs: draft.source_refs.clone(),
            revision: 1,
            status: if item.archived {
                MemoryStatus::Archived
            } else {
                MemoryStatus::Active
            },
            supersedes_id: None,
            conflict_group_id: conflict_group(user_profile_id, &draft),
            pinned: draft.pinned,
            review: ReviewState::Fresh,
            review_reason: None,
            observed_at: draft.observed_at.clone(),
            source_digest: draft.source_digest.clone(),
            source_path: draft.source_path.clone(),
            import_key: Some(import_key),
            legacy_hits: item.hits,
            created_at: now.clone(),
            updated_at: now.clone(),
            archived_at: if item.archived {
                Some(now.clone())
            } else {
                None
            },
            retain_until: None,
        };
        insert_entry(&transaction, &entry)?;
        imported += 1;
    }
    let receipt = MemoryImportRow {
        batch_id: request.batch_id.clone(),
        user_profile_id: user_profile_id.to_string(),
        source_namespace: request.source_namespace.clone(),
        source_digest: request.source_digest.clone(),
        import_version: request.import_version.clone(),
        imported,
        merged,
        skipped,
        diagnostics: diagnostics.clone(),
        recorded_at: now.clone(),
    };
    transaction
        .execute(
            "INSERT INTO memory_imports (batch_id, user_profile_id, source_namespace, \
             source_digest, import_version, imported, merged, skipped, diagnostics, recorded_at) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
            rusqlite::params![
                receipt.batch_id,
                receipt.user_profile_id,
                receipt.source_namespace,
                receipt.source_digest,
                receipt.import_version,
                receipt.imported as i64,
                receipt.merged as i64,
                receipt.skipped as i64,
                serde_json::to_string(&diagnostics).unwrap_or_else(|_| "[]".to_string()),
                receipt.recorded_at
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    transaction
        .commit()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(MemoryImportOutcome::Applied {
        imported: receipt.imported,
        merged: receipt.merged,
        skipped: receipt.skipped,
        receipt,
    })
}

/// The import receipts this profile has, newest first — the migration's audit surface.
pub fn imports(
    connection: &Connection,
    user_profile_id: &str,
) -> Result<Vec<MemoryImportRow>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT batch_id FROM memory_imports WHERE user_profile_id = ?1 \
             ORDER BY recorded_at DESC",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let ids: Vec<String> = statement
        .query_map([user_profile_id], |row| row.get::<_, String>(0))
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for batch_id in ids {
        if let Some(row) = read_import(connection, &batch_id)? {
            out.push(row);
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_retention_window_is_thirty_days() {
        let later = retain_until("2026-11-16T00:00:00.000Z");
        assert_eq!(later, "2026-12-16T00:00:00.000Z");
    }

    #[test]
    fn a_conflict_group_is_the_same_for_the_same_subject_and_value_independent() {
        let draft = MemoryDraft {
            scope: MemoryScope::User,
            scope_id: "user:owner".to_string(),
            kind: MemoryKind::Preference,
            text: "a".to_string(),
            origin: MemoryOrigin::ExplicitUser,
            source_refs: Vec::new(),
            subject_key: Some("theme".to_string()),
            predicate_key: Some("prefers".to_string()),
            valid_from: None,
            valid_until: None,
            pinned: false,
            observed_at: None,
            source_digest: None,
            source_path: None,
        };
        let mut other = draft.clone();
        other.text = "b".to_string();
        assert_eq!(
            conflict_group("user:owner", &draft),
            conflict_group("user:owner", &other)
        );
    }
}
