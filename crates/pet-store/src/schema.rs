//! Store schema, format marker and the two files next to a store that explain
//! why it did or did not open.

use std::path::{Path, PathBuf};

use serde_json::json;

pub const DB_FILE: &str = "harness.sqlite3";
pub const FORMAT_FILE: &str = "store-format.json";
pub const OPEN_FAILURE_FILE: &str = "store-open-failure.md";
pub const BLOBS_DIR: &str = "blobs";

/// The one format version this build writes, and the oldest it may read. A store
/// newer than `MAX` or older than `MIN` is refused, never "best effort opened".
pub const FORMAT_VERSION: i64 = 1;
pub const MIN_READER_VERSION: i64 = 1;
pub const MAX_READER_VERSION: i64 = 1;
pub const FORMAT_MARKER: &str = "pet-store/g1-events-v1";

pub const SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS acceptances (
    dedup_key              TEXT PRIMARY KEY,
    profile_id             TEXT NOT NULL,
    backend_id             TEXT NOT NULL,
    session_id             TEXT NOT NULL,
    branch_id              TEXT NOT NULL,
    submission_id          TEXT NOT NULL,
    payload_digest         TEXT NOT NULL,
    canonicalization_version TEXT NOT NULL,
    receipt_id             TEXT NOT NULL UNIQUE,
    accepted_sequence      INTEGER NOT NULL UNIQUE,
    accepted_at            TEXT NOT NULL,
    status                 TEXT NOT NULL,
    admitted_event_id      TEXT,
    admitted_at            TEXT
);

CREATE INDEX IF NOT EXISTS acceptances_scope
    ON acceptances (session_id, branch_id, submission_id);

CREATE TABLE IF NOT EXISTS events (
    row_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   TEXT NOT NULL,
    branch_id    TEXT NOT NULL,
    sequence     INTEGER NOT NULL,
    event_id     TEXT NOT NULL UNIQUE,
    category     TEXT NOT NULL,
    turn_id      TEXT,
    operation_id TEXT,
    recorded_at  TEXT NOT NULL,
    durable_at   TEXT NOT NULL,
    published_at TEXT,
    transaction_id TEXT NOT NULL,
    envelope     TEXT NOT NULL,
    row_digest   TEXT NOT NULL,
    UNIQUE (session_id, branch_id, sequence)
);

CREATE INDEX IF NOT EXISTS events_published
    ON events (session_id, branch_id, sequence, published_at);

CREATE TABLE IF NOT EXISTS operations (
    operation_id TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL,
    branch_id    TEXT NOT NULL,
    turn_id      TEXT NOT NULL,
    state        TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    detail       TEXT
);

CREATE TABLE IF NOT EXISTS turns (
    turn_id          TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL,
    branch_id        TEXT NOT NULL,
    submission_id    TEXT,
    started_at       TEXT NOT NULL,
    terminal_state   TEXT,
    terminal_event_id TEXT,
    terminal_at      TEXT
);

CREATE TABLE IF NOT EXISTS recovery_audit (
    audit_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    kind       TEXT NOT NULL,
    detail     TEXT NOT NULL
);
"#;

pub const HISTORY_VIEW_SQL: &str = r#"
CREATE INDEX IF NOT EXISTS history_boundary_audits ON recovery_audit(kind);

CREATE VIEW IF NOT EXISTS history_boundaries AS
SELECT json_extract(detail, '$.sessionId') AS session_id,
       json_extract(detail, '$.profileId') AS profile_id,
       json_extract(detail, '$.backendId') AS backend_id,
       MAX(json_extract(detail, '$.throughRowId')) AS floor,
       MAX(json_extract(detail, '$.mode') = 'delete') AS deleted
FROM recovery_audit WHERE kind = 'history_memory_invalidated'
GROUP BY session_id, profile_id, backend_id;

CREATE VIEW IF NOT EXISTS visible_history_events AS
SELECT e.* FROM events e LEFT JOIN history_boundaries b
  ON b.session_id=e.session_id
 AND b.profile_id=json_extract(e.envelope,'$.identity.profileId')
 AND b.backend_id=json_extract(e.envelope,'$.identity.backendId')
WHERE e.published_at IS NOT NULL AND e.row_id > COALESCE(b.floor,0)
AND COALESCE(b.deleted,0)=0;
"#;

pub fn db_path(root: &Path) -> PathBuf {
    root.join(DB_FILE)
}

pub fn format_path(root: &Path) -> PathBuf {
    root.join(FORMAT_FILE)
}

pub fn open_failure_path(root: &Path) -> PathBuf {
    root.join(OPEN_FAILURE_FILE)
}

/// Written on a fresh store and rewritten (atomically) by an upgrade.
pub fn render_format_json(
    written_by: &str,
    written_at: &str,
    object_counts: serde_json::Value,
) -> String {
    let value = json!({
        "formatVersion": FORMAT_VERSION,
        "minReaderVersion": MIN_READER_VERSION,
        "maxReaderVersion": MAX_READER_VERSION,
        "formatMarker": FORMAT_MARKER,
        "writtenBy": written_by,
        "writtenAt": written_at,
        "upgradeChain": [],
        "objectCounts": object_counts,
    });
    let mut text = serde_json::to_string_pretty(&value).expect("format json serializes");
    text.push('\n');
    text
}

/// The refusal note the contract requires next to a store that will not open.
/// It states what was seen, what this build supports, and that the bytes were
/// left exactly as they were.
pub fn render_open_failure(reason: &str, detail: &str, recommendation: &str) -> String {
    format!(
        "# store open refused\n\n\
         - reason: {reason}\n\
         - detail: {detail}\n\
         - supported format range: {MIN_READER_VERSION}..={MAX_READER_VERSION} (this build writes {FORMAT_VERSION})\n\
         - data preserved: the store file, its `-wal`/`-shm` siblings and the blob directory were not modified, \
         deleted or rebuilt.\n\
         - next steps: {recommendation}\n\n\
         This file is written by the harness when it refuses to open a store; \
         it is never an indication that the store was repaired.\n"
    )
}

/// Ledger tables for the one-shot legacy import.
///
/// Additive: an older build (format v1) opening a store that has these tables
/// simply ignores them, and a newer build creates them with `IF NOT EXISTS` on
/// every open so a store created before this feature can still be imported into.
/// That is why this does not bump `format_version`: no existing row or column
/// changes meaning.
/// The retention floor of every `(session, branch)` that has been pruned.
///
/// Additive like the import ledger, and for the same reason: no existing row or
/// column changes meaning, so `format_version` does not move. The table is the
/// store's memory of *what it deliberately removed* — without it, three separate
/// mechanisms would silently break after the first prune:
///
/// 1. sequence allocation (`MAX(sequence)` would restart at 1 on an empty branch),
/// 2. gap detection at open (a missing head looks exactly like mid-log corruption),
/// 3. cursors (a client resuming below the floor must get `cursor_expired`, not an
///    empty replay that looks like "you missed nothing").
pub const RETENTION_SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS retention_floors (
    session_id     TEXT NOT NULL,
    branch_id      TEXT NOT NULL,
    floor_sequence INTEGER NOT NULL,
    pruned_rows    INTEGER NOT NULL,
    pruned_at      TEXT NOT NULL,
    audit_id       INTEGER,
    policy         TEXT NOT NULL,
    PRIMARY KEY (session_id, branch_id)
);
"#;

/// H's refusal of one C4 source row, keyed by the real `events.row_id`.
///
/// Additive like the retention floor: an older build ignores the kind and no existing row
/// or column changes meaning, so `format_version` does not move. The partial unique
/// expression index is what makes "observe the same broken source twice" one audit row;
/// creating it is part of opening the store, so an index that cannot be built fails the
/// open instead of leaving a store that silently answers "not revoked".
pub const C4_SOURCE_REVOCATION_SCHEMA_SQL: &str = r#"
CREATE UNIQUE INDEX IF NOT EXISTS c4_source_original_mismatch_source
    ON recovery_audit (json_extract(detail, '$.sourceRowId'))
    WHERE kind = 'c4_source_original_mismatch_v1';
CREATE INDEX IF NOT EXISTS c4_source_original_mismatch_event
    ON recovery_audit (
        json_extract(detail, '$.eventId'),
        json_extract(detail, '$.profileId'),
        json_extract(detail, '$.sessionId'),
        json_extract(detail, '$.backendId')
    ) WHERE kind = 'c4_source_original_mismatch_v1';
"#;

/// Lookup of the fork declaration that created a branch.
///
/// A fork record lives on the parent branch (`events.branch_id` is the parent's), so
/// `Store::branch_fork` finds it by `payload.branchId` inside the envelope. Without this
/// partial expression index that lookup scans every event of the session on every
/// visibility read; non-branch rows stay out of the index and never evaluate the
/// expression on insert. Created on every open so existing stores gain it too.
pub const BRANCH_FORK_SCHEMA_SQL: &str = r#"
CREATE INDEX IF NOT EXISTS branch_fork_declaration_child
    ON events (session_id, json_extract(envelope,'$.payload.branchId'))
    WHERE category = 'branch';
"#;

/// Pending steering accepted for a running turn, before its first admission into the
/// branch log.
///
/// The row is the replayable fact the in-memory queue projects: it carries the target
/// turn, the turn's user-input generation, the content blob reference and the origin
/// classification. It is additive for the same reason as the other side tables: an older
/// build ignores it, and no existing row or column changes meaning.
pub const PENDING_STEERING_SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS pending_steering (
    profile_id        TEXT NOT NULL,
    backend_id        TEXT NOT NULL,
    session_id        TEXT NOT NULL,
    branch_id         TEXT NOT NULL,
    submission_id     TEXT NOT NULL,
    target_turn_id    TEXT NOT NULL,
    generation        INTEGER NOT NULL,
    receipt_id        TEXT NOT NULL,
    accepted_at       TEXT NOT NULL,
    payload_digest    TEXT NOT NULL,
    content_ref       TEXT NOT NULL,
    source_kind       TEXT NOT NULL,
    machine_subtype   TEXT,
    state             TEXT NOT NULL,
    admitted_event_id TEXT,
    saved_at          TEXT NOT NULL,
    PRIMARY KEY (profile_id, backend_id, session_id, branch_id, submission_id)
);

CREATE INDEX IF NOT EXISTS pending_steering_turn
    ON pending_steering (session_id, branch_id, target_turn_id, generation, state);
"#;

pub const IMPORT_SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS import_bundles (
    bundle_id        TEXT PRIMARY KEY,
    manifest_digest  TEXT NOT NULL,
    tree_digest      TEXT NOT NULL,
    mapping_version  TEXT NOT NULL,
    format_version   INTEGER NOT NULL,
    source_name      TEXT,
    generated_at     TEXT,
    records_seen     INTEGER NOT NULL,
    records_imported INTEGER NOT NULL,
    records_blocked  INTEGER NOT NULL,
    events_written   INTEGER NOT NULL,
    imported_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS import_records (
    bundle_id      TEXT NOT NULL,
    record_id      TEXT NOT NULL,
    kind           TEXT NOT NULL,
    disposition    TEXT NOT NULL,
    reason         TEXT,
    wire_count     INTEGER NOT NULL,
    events_written INTEGER NOT NULL,
    source_file    TEXT,
    source_digest  TEXT,
    imported_at    TEXT NOT NULL,
    PRIMARY KEY (bundle_id, record_id)
);

CREATE TABLE IF NOT EXISTS import_event_map (
    bundle_id    TEXT NOT NULL,
    record_id    TEXT NOT NULL,
    wire_index   INTEGER NOT NULL,
    category     TEXT NOT NULL,
    event_id     TEXT NOT NULL,
    session_id   TEXT NOT NULL,
    branch_id    TEXT NOT NULL,
    sequence     INTEGER NOT NULL,
    source_file  TEXT,
    source_digest TEXT,
    imported_at  TEXT NOT NULL,
    PRIMARY KEY (bundle_id, record_id, wire_index)
);

CREATE INDEX IF NOT EXISTS import_event_map_event ON import_event_map (event_id);
"#;

#[cfg(test)]
mod tests {
    #[test]
    fn branch_fork_child_index_is_created_on_reopen() {
        let root = std::env::temp_dir().join(format!(
            "pet-schema-branch-fork-index-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("clock")
                .as_nanos()
        ));
        let options =
            || crate::StoreOptions::new(root.join("store"), "profile:schema", "instance:schema", 1);
        let store = crate::Store::open(options()).expect("fresh store opens");
        drop(store);

        let db_path = super::db_path(&root.join("store"));
        let raw = rusqlite::Connection::open(&db_path).expect("raw store connection");
        raw.execute_batch("DROP INDEX branch_fork_declaration_child")
            .expect("drop index to simulate a store written before it existed");
        drop(raw);

        let store = crate::Store::open(options()).expect("existing store reopens");
        assert!(store
            .branch_fork("session:schema", "branch:child")
            .expect("branch fork read")
            .is_none());
        drop(store);

        let raw = rusqlite::Connection::open(&db_path).expect("raw store connection");
        let count: i64 = raw
            .query_row(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND name = ?1",
                ["branch_fork_declaration_child"],
                |row| row.get(0),
            )
            .expect("index lookup");
        assert_eq!(count, 1);
        drop(raw);
        let _ = std::fs::remove_dir_all(&root);
    }
}
