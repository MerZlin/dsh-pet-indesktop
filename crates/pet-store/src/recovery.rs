//! Open-time verification: format gate, page check, row checksums, and the
//! tail-versus-mid-log decision.
//!
//! The distinction is computed, not inferred from "did it open": an undecodable row or a
//! sequence gap at or below its branch's published boundary is mid-log corruption (refuse,
//! preserve, export read-only). A bounded physical suffix of damaged rows strictly above
//! each row's own branch boundary can be truncated only when every row in the suffix is
//! unpublished.
//!
//! Both boundaries are `(session, branch)` facts. Sequence numbers restart at 1 in every
//! branch and each branch publishes on its own, so a store-wide maximum says nothing about
//! whether one branch's row is published: a short branch's unpublished row 3 is still an
//! unpublished row when a long branch has published a thousand.

use std::collections::BTreeMap;

use rusqlite::Connection;
use serde::{Deserialize, Serialize};
use serde_json::json;

use pet_kernel::canonical::canonicalize;
use pet_kernel::time::now_rfc3339_millis;
use pet_kernel::{Category, EventEnvelope, FsyncScope};

use crate::error::{classify_sqlite, CorruptionKind, StoreError};
use crate::schema;

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TailTruncation {
    pub dropped_rows: u64,
    pub first_dropped_sequence: u64,
    pub dropped_bytes: u64,
    pub last_transaction_id: String,
    pub last_sequence: u64,
    pub bounded_by_rows: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SequenceGap {
    pub session_id: String,
    pub branch_id: String,
    pub missing_after_sequence: u64,
    pub beyond_published_boundary: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AuditEntry {
    pub at: String,
    pub kind: String,
    pub detail: serde_json::Value,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecoveryReport {
    pub format_version: i64,
    pub format_marker: String,
    pub journal_mode: String,
    pub synchronous: String,
    pub quick_check: String,
    pub last_published_sequence: u64,
    pub last_sequence: u64,
    pub fsync_scope: FsyncScope,
    pub truncation: Option<TailTruncation>,
    pub gaps: Vec<SequenceGap>,
    pub audit: Vec<AuditEntry>,
}

struct ScannedRow {
    row_id: i64,
    session_id: String,
    branch_id: String,
    sequence: i64,
    transaction_id: String,
    published_at: Option<String>,
    envelope: String,
    row_digest: String,
    envelope_bytes: u64,
    bad: Option<String>,
}

/// The last sequence one branch has published (`0` when it has published nothing).
///
/// Sequences are branch-local, so this is the only number that can answer "was this row
/// published" for a given row; the store-wide maximum belongs to whichever branch got
/// furthest and says nothing about the others.
fn published_through(
    boundaries: &BTreeMap<(&str, &str), u64>,
    session_id: &str,
    branch_id: &str,
) -> u64 {
    boundaries
        .get(&(session_id, branch_id))
        .copied()
        .unwrap_or(0)
}

/// Runs all open-time checks on the write connection. On success the connection
/// is in a state the writer thread may use; on failure the store is refused and
/// the caller never serves a half-recovered database.
pub fn verify_and_recover(
    conn: &mut Connection,
    root: &std::path::Path,
    max_tail_rows: u64,
    fsync_scope: FsyncScope,
) -> Result<RecoveryReport, StoreError> {
    let (format_version, format_marker) = read_format_meta(conn, root)?;
    let journal_mode = read_pragma(conn, "journal_mode")?;
    let synchronous = read_pragma(conn, "synchronous")?;
    let quick_check = read_pragma(conn, "quick_check")?;
    if !quick_check.eq_ignore_ascii_case("ok") {
        let detail = format!("PRAGMA quick_check reported {quick_check:?}");
        write_open_failure(root, "page-level corruption", &detail)?;
        return Err(StoreError::Corrupt {
            kind: CorruptionKind::MidLogPage,
            detail,
            report: schema::open_failure_path(root),
        });
    }

    let rows = scan_rows(conn)?;
    // Publishing is branch-local, so the boundary that decides "published or not" is
    // per `(session, branch)`. `last_published_sequence` (the store-wide maximum) is a
    // summary for the report and nothing else: a branch's sequences restart at 1, so no
    // global number can say whether *that* branch's row 3 was published.
    let mut published_boundaries: BTreeMap<(&str, &str), u64> = BTreeMap::new();
    for row in &rows {
        if row.published_at.is_some() {
            let boundary = published_boundaries
                .entry((row.session_id.as_str(), row.branch_id.as_str()))
                .or_insert(0);
            *boundary = (*boundary).max(row.sequence as u64);
        }
    }
    let last_published_sequence = published_boundaries.values().copied().max().unwrap_or(0);
    let last_sequence = rows
        .iter()
        .filter(|row| row.bad.is_none())
        .map(|row| row.sequence)
        .max()
        .unwrap_or(0) as u64;

    let mut audit = Vec::new();
    let mut truncation: Option<TailTruncation> = None;

    let first_bad = rows.iter().position(|row| row.bad.is_some());
    if let Some(first_bad) = first_bad {
        let bad_suffix = rows[first_bad..].iter().all(|row| row.bad.is_some());
        let bad_count = (rows.len() - first_bad) as u64;
        let first_bad_row = &rows[first_bad];
        // A truncatable suffix is bounded twice: physically (it starts at the first
        // damaged row in row_id order and every row after it is damaged too) and per row
        // (each row is unpublished *and* strictly above its own branch's published
        // boundary). The second test is per row because a suffix can span branches, and
        // each branch has its own boundary.
        let outside_published = |row: &ScannedRow| {
            row.published_at.is_some()
                || row.sequence as u64
                    <= published_through(&published_boundaries, &row.session_id, &row.branch_id)
        };
        let offender = rows[first_bad..].iter().find(|row| outside_published(row));
        if bad_suffix && offender.is_none() && bad_count <= max_tail_rows {
            let dropped_bytes: u64 = rows[first_bad..].iter().map(|row| row.envelope_bytes).sum();
            let last_good = rows[..first_bad].last();
            let (last_transaction_id, last_good_sequence) = match last_good {
                Some(row) => (row.transaction_id.clone(), row.sequence as u64),
                None => (String::new(), 0),
            };
            let row_ids: Vec<i64> = rows[first_bad..].iter().map(|row| row.row_id).collect();
            let transaction = conn
                .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
                .map_err(|error| classify_sqlite(&error))?;
            for row_id in &row_ids {
                transaction
                    .execute("DELETE FROM events WHERE row_id = ?1", [row_id])
                    .map_err(|error| classify_sqlite(&error))?;
            }
            let entry = TailTruncation {
                dropped_rows: bad_count,
                first_dropped_sequence: first_bad_row.sequence as u64,
                dropped_bytes,
                last_transaction_id,
                last_sequence: last_good_sequence,
                bounded_by_rows: max_tail_rows,
            };
            let detail = json!({
                "droppedRows": entry.dropped_rows,
                "firstDroppedSequence": entry.first_dropped_sequence,
                "droppedBytes": entry.dropped_bytes,
                "lastSuccessfulTransactionId": entry.last_transaction_id,
                "lastSuccessfulSequence": entry.last_sequence,
                "reason": first_bad_row.bad,
            });
            record_audit(&transaction, "tail_truncated", &detail)?;
            transaction
                .commit()
                .map_err(|error| classify_sqlite(&error))?;
            audit.push(AuditEntry {
                at: now_ts(),
                kind: "tail_truncated".to_string(),
                detail,
            });
            truncation = Some(entry);
        } else {
            // Name the row that makes the suffix untruncatable: the first row that is
            // published or inside its own branch's published region when there is one,
            // and otherwise say which of the two remaining bounds the suffix failed.
            let offending = offender.unwrap_or(first_bad_row);
            let boundary = published_through(
                &published_boundaries,
                &offending.session_id,
                &offending.branch_id,
            );
            let mut detail = format!(
                "row id {} (sequence {}, branch {}/{}) is unreadable: {}; {} bad row(s) \
                 starting there",
                offending.row_id,
                offending.sequence,
                offending.session_id,
                offending.branch_id,
                offending.bad.as_deref().unwrap_or("unknown"),
                bad_count
            );
            if offender.is_some() {
                detail.push_str(&format!(
                    "; that branch published through {boundary}{}",
                    if offending.published_at.is_some() {
                        ", and this row is published"
                    } else {
                        ""
                    }
                ));
            } else if !bad_suffix {
                detail
                    .push_str("; the damage is not the physical tail (a readable row follows it)");
            } else {
                detail.push_str(&format!(", above the {max_tail_rows}-row tail bound"));
            }
            record_audit(
                conn,
                "mid_log_corruption",
                &json!({
                    "detail": detail,
                    "rowId": offending.row_id,
                    "sequence": offending.sequence,
                    "sessionId": offending.session_id,
                    "branchId": offending.branch_id,
                    "branchPublishedThrough": boundary,
                }),
            )?;
            write_open_failure(root, "mid-log corruption (row level)", &detail)?;
            return Err(StoreError::Corrupt {
                kind: CorruptionKind::MidLogRow,
                detail,
                report: schema::open_failure_path(root),
            });
        }
    }

    let gaps = detect_gaps(conn, &published_boundaries, &{
        let mut floors: std::collections::BTreeMap<(String, String), u64> = Default::default();
        for (session, branch, floor) in crate::retention::read_floors(conn)? {
            floors.insert((session, branch), floor);
        }
        floors
    })?;
    for gap in &gaps {
        if !gap.beyond_published_boundary {
            let detail = format!(
                "sequence gap after {} in {}/{} inside the published region",
                gap.missing_after_sequence, gap.session_id, gap.branch_id
            );
            write_open_failure(root, "mid-log corruption (sequence gap)", &detail)?;
            return Err(StoreError::Corrupt {
                kind: CorruptionKind::MidLogRow,
                detail,
                report: schema::open_failure_path(root),
            });
        }
        record_audit(
            conn,
            "sequence_gap_beyond_published",
            &json!({
                "sessionId": gap.session_id,
                "branchId": gap.branch_id,
                "missingAfterSequence": gap.missing_after_sequence,
            }),
        )?;
        audit.push(AuditEntry {
            at: now_ts(),
            kind: "sequence_gap_beyond_published".to_string(),
            detail: json!({
                "sessionId": gap.session_id,
                "branchId": gap.branch_id,
                "missingAfterSequence": gap.missing_after_sequence,
            }),
        });
    }

    Ok(RecoveryReport {
        format_version,
        format_marker,
        journal_mode,
        // PRAGMA reports the numeric level; the report says FULL, not "2".
        synchronous: match synchronous.as_str() {
            "2" => "FULL".to_string(),
            "1" => "NORMAL".to_string(),
            "0" => "OFF".to_string(),
            "3" => "EXTRA".to_string(),
            other => other.to_string(),
        },
        quick_check,
        last_published_sequence,
        last_sequence,
        fsync_scope,
        truncation,
        gaps,
        audit,
    })
}

fn read_format_meta(
    conn: &Connection,
    root: &std::path::Path,
) -> Result<(i64, String), StoreError> {
    let version: Option<String> = conn
        .query_row(
            "SELECT value FROM meta WHERE key = 'format_version'",
            [],
            |row| row.get(0),
        )
        .ok();
    let marker: Option<String> = conn
        .query_row(
            "SELECT value FROM meta WHERE key = 'format_marker'",
            [],
            |row| row.get(0),
        )
        .ok();
    let Some(version) = version else {
        let detail = "the store has no format_version row".to_string();
        write_open_failure(root, "missing format marker", &detail)?;
        return Err(StoreError::FormatMarkerMissing {
            report: schema::open_failure_path(root),
        });
    };
    let version: i64 = version.parse().map_err(|_| StoreError::FormatUnsupported {
        found: -1,
        min_supported: schema::MIN_READER_VERSION,
        max_supported: schema::MAX_READER_VERSION,
        report: schema::open_failure_path(root),
    })?;
    if version < schema::MIN_READER_VERSION || version > schema::MAX_READER_VERSION {
        let detail = format!("store format_version is {version}");
        write_open_failure(root, "unsupported store format", &detail)?;
        return Err(StoreError::FormatUnsupported {
            found: version,
            min_supported: schema::MIN_READER_VERSION,
            max_supported: schema::MAX_READER_VERSION,
            report: schema::open_failure_path(root),
        });
    }
    let Some(marker) = marker else {
        let detail = "the store has no format_marker row".to_string();
        write_open_failure(root, "missing format marker", &detail)?;
        return Err(StoreError::FormatMarkerMissing {
            report: schema::open_failure_path(root),
        });
    };
    if marker != schema::FORMAT_MARKER {
        let detail = format!("format_marker is {marker:?}");
        write_open_failure(root, "store format marker mismatch", &detail)?;
        return Err(StoreError::FormatMarkerMismatch {
            expected: schema::FORMAT_MARKER.to_string(),
            found: marker,
            report: schema::open_failure_path(root),
        });
    }
    Ok((version, marker))
}

fn read_pragma(conn: &Connection, pragma: &str) -> Result<String, StoreError> {
    let sql = format!("PRAGMA {pragma}");
    conn.query_row(&sql, [], |row| {
        let value: rusqlite::types::Value = row.get(0)?;
        Ok(match value {
            rusqlite::types::Value::Text(text) => text,
            rusqlite::types::Value::Integer(int) => int.to_string(),
            rusqlite::types::Value::Real(real) => real.to_string(),
            rusqlite::types::Value::Null => String::new(),
            rusqlite::types::Value::Blob(_) => "<blob>".to_string(),
        })
    })
    .map_err(|error| classify_sqlite(&error))
}

fn scan_rows(conn: &Connection) -> Result<Vec<ScannedRow>, StoreError> {
    let mut statement = conn
        .prepare(
            "SELECT row_id, session_id, branch_id, sequence, transaction_id, published_at, \
             envelope, row_digest FROM events ORDER BY row_id",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([], |row| {
            Ok(ScannedRow {
                row_id: row.get(0)?,
                session_id: row.get(1)?,
                branch_id: row.get(2)?,
                sequence: row.get(3)?,
                transaction_id: row.get(4)?,
                published_at: row.get(5)?,
                envelope: row.get(6)?,
                row_digest: row.get(7)?,
                envelope_bytes: 0,
                bad: None,
            })
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<ScannedRow>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;

    let mut out = Vec::with_capacity(rows.len());
    for mut row in rows {
        row.envelope_bytes = row.envelope.len() as u64;
        row.bad = row_check(&row.envelope, &row.row_digest);
        out.push(row);
    }
    Ok(out)
}

/// Recomputes the row checksum from the stored bytes. `None` means the row is
/// fine; `Some(reason)` is the corruption evidence.
pub fn row_check(envelope: &str, row_digest: &str) -> Option<String> {
    let value: serde_json::Value = match serde_json::from_str(envelope) {
        Ok(value) => value,
        Err(error) => return Some(format!("envelope is not JSON: {error}")),
    };
    let canonical = match canonicalize(&value) {
        Ok(text) => text,
        Err(error) => return Some(format!("envelope cannot be canonicalized: {error}")),
    };
    let recomputed = pet_kernel::canonical::sha256_digest(canonical.as_bytes());
    if recomputed == row_digest {
        return None;
    }
    // Compatibility window: rows written before the float-spelling fix were digested over
    // the exact bytes stored (which was then also the canonical text). Re-canonicalising
    // them under the current rules can legitimately produce a different spelling, so a
    // store written by that build would be judged corrupt on open
    // (`evidence/45/d1-coding/FINDING-store-digest.md`). Accepting the row when its stored
    // digest equals the digest of its own stored bytes does not weaken tamper detection —
    // editing those bytes breaks both values — it only stops a good row from being called
    // corrupt because the canonicaliser improved under it.
    let raw = pet_kernel::canonical::sha256_digest(envelope.as_bytes());
    if raw == row_digest {
        return None;
    }
    Some(format!(
        "row digest {row_digest} does not match recomputed {recomputed} (nor its own bytes {raw})"
    ))
}

fn detect_gaps(
    conn: &Connection,
    published_boundaries: &BTreeMap<(&str, &str), u64>,
    floors: &BTreeMap<(String, String), u64>,
) -> Result<Vec<SequenceGap>, StoreError> {
    let mut statement = conn
        .prepare(
            "SELECT session_id, branch_id, MIN(sequence), MAX(sequence), COUNT(*) \
             FROM events GROUP BY session_id, branch_id",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let branches = statement
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, i64>(2)?,
                row.get::<_, i64>(3)?,
                row.get::<_, i64>(4)?,
            ))
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;

    let mut gaps = Vec::new();
    for (session_id, branch_id, min, max, count) in branches {
        // The boundary this branch's rows are judged against: its own published
        // watermark, never another branch's. A gap entirely above it is a loss of
        // never-published rows (audited); one that reaches into it is lost published
        // history (refused).
        let published = published_through(published_boundaries, &session_id, &branch_id);
        // A pruned head is not a gap: the retention floor says which sequence this
        // branch legitimately starts at now. Without this the store would refuse to
        // open its own pruned history as "mid-log corruption (sequence gap)".
        let floor = floors
            .get(&(session_id.clone(), branch_id.clone()))
            .copied()
            .unwrap_or(0) as i64;
        let expected_first = floor + 1;
        if min > expected_first {
            gaps.push(SequenceGap {
                session_id: session_id.clone(),
                branch_id: branch_id.clone(),
                missing_after_sequence: floor.max(0) as u64,
                beyond_published_boundary: (floor.max(0) as u64 + 1) > published,
            });
        }
        if max - min + 1 == count {
            continue;
        }
        // A branch that is not contiguous: find the first hole for the report.
        let mut statement = conn
            .prepare(
                "SELECT sequence FROM events WHERE session_id = ?1 AND branch_id = ?2 \
                 ORDER BY sequence",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let sequences: Vec<i64> = statement
            .query_map([&session_id, &branch_id], |row| row.get(0))
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        let mut previous = floor;
        for sequence in sequences {
            // A protected lane record may survive below a floor that moved past it; the
            // floor already explains everything at or below it, so only rows above it
            // have to be contiguous.
            if sequence <= floor {
                continue;
            }
            if sequence != previous + 1 {
                gaps.push(SequenceGap {
                    session_id: session_id.clone(),
                    branch_id: branch_id.clone(),
                    missing_after_sequence: previous.max(0) as u64,
                    // The hole starts at `previous + 1`; whether it is published is
                    // decided by the first missing sequence, not by the next surviving
                    // one (a wide hole can straddle the boundary).
                    beyond_published_boundary: (previous.max(0) as u64 + 1) > published,
                });
                break;
            }
            previous = sequence;
        }
    }
    Ok(gaps)
}

pub fn record_audit(
    conn: &Connection,
    kind: &str,
    detail: &serde_json::Value,
) -> Result<(), StoreError> {
    conn.execute(
        "INSERT INTO recovery_audit (at, kind, detail) VALUES (?1, ?2, ?3)",
        rusqlite::params![
            now_ts(),
            kind,
            serde_json::to_string(detail).unwrap_or_default()
        ],
    )
    .map_err(|error| classify_sqlite(&error))?;
    Ok(())
}

pub fn read_audit(conn: &Connection, limit: u32) -> Result<Vec<AuditEntry>, StoreError> {
    let mut statement = conn
        .prepare("SELECT at, kind, detail FROM recovery_audit ORDER BY audit_id DESC LIMIT ?1")
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([limit], |row| {
            let detail: String = row.get(2)?;
            Ok(AuditEntry {
                at: row.get(0)?,
                kind: row.get(1)?,
                detail: serde_json::from_str(&detail).unwrap_or(serde_json::Value::Null),
            })
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(rows)
}

fn write_open_failure(
    root: &std::path::Path,
    reason: &str,
    detail: &str,
) -> Result<(), StoreError> {
    let text = schema::render_open_failure(
        reason,
        detail,
        "restore from a backup taken before the damage, or export the intact range read-only and \
         rebuild; do not delete or re-initialise this store",
    );
    std::fs::write(schema::open_failure_path(root), text)
        .map_err(|error| StoreError::Io(format!("cannot write open-failure note: {error}")))
}

fn now_ts() -> String {
    now_rfc3339_millis()
}

/// Writes the readable sidecar that names the format this store is in.
pub fn write_format_sidecar(
    root: &std::path::Path,
    written_by: &str,
    object_counts: serde_json::Value,
) -> Result<(), StoreError> {
    let text = schema::render_format_json(written_by, &now_rfc3339_millis(), object_counts);
    let path = schema::format_path(root);
    let tmp = path.with_extension("json.tmp");
    std::fs::write(&tmp, text)
        .map_err(|error| StoreError::Io(format!("cannot write format sidecar: {error}")))?;
    std::fs::rename(&tmp, &path)
        .map_err(|error| StoreError::Io(format!("cannot publish format sidecar: {error}")))?;
    Ok(())
}

/// Decodes a stored envelope back into the kernel type. Shared by recovery and
/// the read path so both agree on what "the row is intact" means.
pub fn decode_envelope(
    envelope: &str,
    row_digest: &str,
    published_at: Option<&str>,
) -> Result<EventEnvelope, StoreError> {
    if let Some(reason) = row_check(envelope, row_digest) {
        return Err(StoreError::Corrupt {
            kind: CorruptionKind::MidLogRow,
            detail: reason,
            report: std::path::PathBuf::new(),
        });
    }
    let value: serde_json::Value = serde_json::from_str(envelope)
        .map_err(|error| StoreError::Sqlite(format!("envelope decode: {error}")))?;
    let event: EventEnvelope = serde_json::from_value(value)
        .map_err(|error| StoreError::Sqlite(format!("envelope shape: {error}")))?;
    match published_at {
        Some(published_at) => Ok(event.published(published_at)),
        None => Ok(event),
    }
}

pub fn category_name(category: Category) -> &'static str {
    match category {
        Category::UserIntent => "user_intent",
        Category::ModelMessage => "model_message",
        Category::ToolCall => "tool_call",
        Category::ToolResult => "tool_result",
        Category::OperationTransition => "operation_transition",
        Category::PermissionDecision => "permission_decision",
        Category::ContextCompaction => "context_compaction",
        Category::Branch => "branch",
        Category::VerificationEvidence => "verification_evidence",
        Category::Delivery => "delivery",
        Category::TurnTerminal => "turn_terminal",
        Category::CancelResolution => "cancel_resolution",
        Category::QuestionPending => "question_pending",
        Category::QuestionAnswered => "question_answered",
        Category::ContextProjection => "context_projection",
        Category::PlanRevision => "plan_revision",
        Category::SteeringReceipt => "steering_receipt",
        Category::LiveContextBlock => "live_context_block",
        Category::ContextFoldDeclined => "context_fold_declined",
        Category::SideQuestionStarted => "side_question_started",
        Category::SideQuestionCompleted => "side_question_completed",
        Category::SideQuestionFailed => "side_question_failed",
        Category::SideQuestionCancelled => "side_question_cancelled",
    }
}
