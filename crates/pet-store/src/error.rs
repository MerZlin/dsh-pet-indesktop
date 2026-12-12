//! Store errors, each mapped to exactly one of the four failure classes the
//! durability contract keeps apart (disk full, write failure, bad tail,
//! mid-log corruption) plus the two open-time gates (lease, format).

use std::path::PathBuf;

use pet_kernel::DedupKey;

use crate::lease::LeaseHolder;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CorruptionKind {
    /// Undecodable or checksum-failing rows at the very end of the log, beyond
    /// the last published boundary. Bounded truncation is allowed, with audit.
    Tail,
    /// A bad row inside the committed region: no truncation, no skipping.
    MidLogRow,
    /// `PRAGMA quick_check` failed: the pages themselves are damaged.
    MidLogPage,
    /// Page-level failure that surfaced after a successful open (write path).
    PostOpenPage,
    /// Blob bytes do not match their content address.
    Blob,
}

impl CorruptionKind {
    pub fn as_str(self) -> &'static str {
        match self {
            CorruptionKind::Tail => "tail",
            CorruptionKind::MidLogRow => "mid_log_row",
            CorruptionKind::MidLogPage => "mid_log_page",
            CorruptionKind::PostOpenPage => "post_open_page",
            CorruptionKind::Blob => "blob",
        }
    }
}

#[derive(Debug)]
pub enum StoreError {
    LeaseHeld {
        path: PathBuf,
        /// Boxed because the diagnostics are rich and the error travels through
        /// every store call; the enum must stay small enough to sit in a `Result`.
        holder: Option<Box<LeaseHolder>>,
    },
    FormatUnsupported {
        found: i64,
        min_supported: i64,
        max_supported: i64,
        report: PathBuf,
    },
    FormatMarkerMissing {
        report: PathBuf,
    },
    FormatMarkerMismatch {
        expected: String,
        found: String,
        report: PathBuf,
    },
    Corrupt {
        kind: CorruptionKind,
        detail: String,
        report: PathBuf,
    },
    SubmissionConflict(Box<SubmissionConflictDetail>),
    StorageFull(String),
    StorageIo(String),
    NotFound(String),
    IllegalState(String),
    /// A branch switch cannot be turned into history.
    ///
    /// Its own variant because the decision is its own: the record, the anchor and the
    /// cut are on disk and none of them can be re-established, so the caller must report
    /// "this branch cannot be rebuilt" — never a shorter history that looks like the
    /// whole one. `reason` is a machine token (`anchor_missing`, `cut_mismatch`,
    /// `cut_below_retention_floor`, `anchor_foreign`, `fork_declaration_conflict`,
    /// `competing_head`, `fork_cycle`, `lineage_too_deep`, `history_moved`,
    /// `anchor_absent`, `anchor_unpublished`, `anchor_not_a_user_message`,
    /// `anchor_turn_mismatch`, `cut_above_parent`, `self_parent`).
    BranchUnrecoverable {
        branch_id: String,
        reason: &'static str,
        detail: String,
    },
    /// Another connection held a lock SQLite needed and the wait ran out.
    ///
    /// This is its own variant rather than a `Sqlite` string because the decision a
    /// caller has to make depends on it: a lock conflict is *transient and positional*
    /// (someone else is writing right now), while an I/O or corruption failure is not.
    /// Flattened into `storage_io_error` a lock was indistinguishable from a broken
    /// disk, and the finalize path treated both as terminal (H0-VERIFY §1.2 red 1).
    Busy(String),
    Sqlite(String),
    Io(String),
}

impl StoreError {
    /// The machines-readable code a client sees. `submission_conflict` is a
    /// business outcome, not a storage fault, but it travels the same way.
    pub fn code(&self) -> &'static str {
        match self {
            StoreError::LeaseHeld { .. } => "lease_held",
            StoreError::FormatUnsupported { .. }
            | StoreError::FormatMarkerMissing { .. }
            | StoreError::FormatMarkerMismatch { .. } => "store_format_unsupported",
            StoreError::Corrupt { kind, .. } => match kind {
                CorruptionKind::Blob => "blob_missing",
                _ => "storage_corrupt",
            },
            StoreError::SubmissionConflict(_) => "submission_conflict",
            StoreError::StorageFull(_) => "storage_full",
            StoreError::StorageIo(_) => "storage_io_error",
            StoreError::NotFound(_) => "not_found",
            StoreError::IllegalState(_) => "illegal_state",
            StoreError::BranchUnrecoverable { .. } => "branch_unrecoverable",
            StoreError::Busy(_) => "storage_busy",
            StoreError::Sqlite(_) | StoreError::Io(_) => "storage_io_error",
        }
    }

    /// True when the failure is another connection holding a lock, i.e. the one
    /// failure a repeated write can cure.
    pub fn is_lock_conflict(&self) -> bool {
        matches!(self, StoreError::Busy(_))
    }

    pub fn is_io_failure(&self) -> bool {
        matches!(
            self,
            StoreError::StorageFull(_) | StoreError::StorageIo(_) | StoreError::Io(_)
        )
    }
}

impl std::fmt::Display for StoreError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            StoreError::LeaseHeld { path, holder } => match holder {
                Some(holder) => write!(
                    formatter,
                    "lease held by {} epoch {} (pid {}); lease file {}",
                    holder.instance_id,
                    holder.instance_epoch,
                    holder.pid,
                    path.display()
                ),
                None => write!(formatter, "lease held; lease file {}", path.display()),
            },
            StoreError::FormatUnsupported {
                found,
                min_supported,
                max_supported,
                report,
            } => write!(
                formatter,
                "store format {found} is outside the supported range \
                 {min_supported}..={max_supported}; see {}",
                report.display()
            ),
            StoreError::FormatMarkerMissing { report } => write!(
                formatter,
                "store has no format marker; see {}",
                report.display()
            ),
            StoreError::FormatMarkerMismatch {
                expected,
                found,
                report,
            } => write!(
                formatter,
                "format marker is {found:?}, expected {expected:?}; see {}",
                report.display()
            ),
            StoreError::Corrupt {
                kind,
                detail,
                report,
            } => write!(
                formatter,
                "{} corruption: {detail}; see {}",
                kind.as_str(),
                report.display()
            ),
            StoreError::SubmissionConflict(detail) => write!(
                formatter,
                "submission_conflict for {}: stored {} != offered {}",
                detail.dedup_key.submission_id, detail.stored_digest, detail.offered_digest
            ),
            StoreError::StorageFull(detail) => write!(formatter, "storage_full: {detail}"),
            StoreError::StorageIo(detail) => write!(formatter, "storage_io_error: {detail}"),
            StoreError::NotFound(detail) => write!(formatter, "not_found: {detail}"),
            StoreError::IllegalState(detail) => write!(formatter, "illegal_state: {detail}"),
            StoreError::BranchUnrecoverable {
                branch_id,
                reason,
                detail,
            } => write!(
                formatter,
                "branch_unrecoverable: branch {branch_id}: {reason}: {detail}"
            ),
            StoreError::Busy(detail) => write!(formatter, "storage_busy: {detail}"),
            StoreError::Sqlite(detail) => write!(formatter, "sqlite: {detail}"),
            StoreError::Io(detail) => write!(formatter, "io: {detail}"),
        }
    }
}

impl std::error::Error for StoreError {}

#[derive(Clone, Debug)]
pub struct SubmissionConflictDetail {
    pub dedup_key: DedupKey,
    pub stored_digest: String,
    pub offered_digest: String,
}

/// A lock-family failure, named so the next occurrence is diagnosable.
///
/// `database is locked` on its own says nothing about **which** lock was refused:
/// `SQLITE_BUSY` (another writer holds the write lock), `SQLITE_BUSY_SNAPSHOT` (a
/// deferred read→write upgrade lost its snapshot; the busy handler is not invoked for
/// it), `SQLITE_BUSY_RECOVERY` (the WAL index could not be recovered) and
/// `SQLITE_LOCKED` (a table inside the same connection) are four different facts with
/// four different fixes, and the flattened message made them indistinguishable
/// (D4.5-A8 §13: one observed `sqlite: database is locked` in a 200-turn burst that
/// could not be reproduced). Primary and extended result codes are now part of the
/// text; nothing else about the classification changes.
fn lock_family_detail(error: &rusqlite::Error, text: &str) -> String {
    match error {
        rusqlite::Error::SqliteFailure(failure, _) => {
            // The primary result code is the low byte of the extended one. It must be
            // read this way: `failure.code` is rusqlite's **own** enum, whose
            // discriminants are ordinals (`DatabaseBusy` is 3, not 5), so comparing
            // that against SQLite's numbers silently matches the wrong family.
            let extended = failure.extended_code;
            let primary = extended & 0xff;
            // 5 = SQLITE_BUSY, 6 = SQLITE_LOCKED: 261 is BUSY_RECOVERY, 517 is
            // BUSY_SNAPSHOT, and neither of those is retried by SQLite's busy handler —
            // which is exactly why "database is locked" alone cannot say whether a
            // longer timeout would have helped.
            if primary == 5 || primary == 6 {
                return format!("{text} (sqlite primary {primary}, extended {extended})");
            }
            text.to_string()
        }
        _ => text.to_string(),
    }
}

pub fn classify_sqlite(error: &rusqlite::Error) -> StoreError {
    let text = lock_family_detail(error, &error.to_string());
    match error {
        rusqlite::Error::SqliteFailure(failure, _) => {
            // Primary result codes: 5 = SQLITE_BUSY, 6 = SQLITE_LOCKED (both are
            // "someone else holds it"), 13 = SQLITE_FULL, 8 = SQLITE_READONLY,
            // 10 = SQLITE_IOERR, 26 = SQLITE_NOTADB, 11 = SQLITE_CORRUPT.
            // The primary code is the low byte of the extended one; see
            // `lock_family_detail` for why `failure.code` cannot be compared against
            // SQLite's numbers.
            let primary = failure.extended_code & 0xff;
            if primary == 5 || primary == 6 {
                return StoreError::Busy(text);
            }
            match failure.code {
                rusqlite::ErrorCode::DiskFull => StoreError::StorageFull(text),
                rusqlite::ErrorCode::ReadOnly => StoreError::StorageIo(text),
                rusqlite::ErrorCode::SystemIoFailure => StoreError::StorageIo(text),
                rusqlite::ErrorCode::NotADatabase => StoreError::Sqlite(text),
                rusqlite::ErrorCode::DatabaseCorrupt => StoreError::Sqlite(text),
                _ => StoreError::Sqlite(text),
            }
        }
        _ => StoreError::Sqlite(text),
    }
}
