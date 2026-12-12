//! One-shot import of a legacy migration bundle.
//!
//! The importer is a *history projector*, not an executor: it writes event rows,
//! a per-record ledger and an event map, and nothing else. It never constructs a
//! provider, never runs a tool and never invents verification evidence — the
//! caller (the `pet-harness import` command) has no access to any of those.
//!
//! Everything the batch contains is written in one transaction. A failure at any
//! point leaves the store exactly as it was, which is what "conflicts and
//! corruption must not leave half a bundle" means in practice.

use rusqlite::Connection;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use pet_kernel::event::{Category, EventEnvelope, FsyncScope};
use pet_kernel::time::now_rfc3339_millis;
use pet_kernel::Identity;

use crate::error::{classify_sqlite, StoreError};
use crate::schema::IMPORT_SCHEMA_SQL;

/// One event to import. The envelope is already assembled and contract-validated
/// by the caller; the store only assigns `sequence`, `watermark` and the
/// transaction id.
#[derive(Clone, Debug)]
pub struct ImportEventSpec {
    pub event_id: String,
    pub category: Category,
    pub identity: Identity,
    pub payload: Value,
    pub recorded_at: String,
}

/// The disposition of one source record in the ledger.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ImportDisposition {
    /// At least one wire became an event.
    Imported,
    /// The record has wires but every one is `blocked`: the facts stay in the
    /// bundle, nothing is claimed as history.
    Blocked,
    /// The record has no harness representation at all (session metadata, job).
    NotRepresentable,
}

impl ImportDisposition {
    pub fn as_str(self) -> &'static str {
        match self {
            ImportDisposition::Imported => "imported",
            ImportDisposition::Blocked => "blocked",
            ImportDisposition::NotRepresentable => "not_representable",
        }
    }
}

#[derive(Clone, Debug)]
pub struct ImportRecordSpec {
    pub record_id: String,
    pub kind: String,
    pub disposition: ImportDisposition,
    pub reason: Option<String>,
    pub wire_count: u64,
    pub source_file: Option<String>,
    pub source_digest: Option<String>,
    /// `(wire index, event)` pairs, in source order.
    pub events: Vec<(u32, ImportEventSpec)>,
}

#[derive(Clone, Debug)]
pub struct ImportBatch {
    pub bundle_id: String,
    pub manifest_digest: String,
    pub tree_digest: String,
    pub mapping_version: String,
    pub format_version: i64,
    pub source_name: Option<String>,
    pub generated_at: Option<String>,
    pub records: Vec<ImportRecordSpec>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImportOutcome {
    /// True when this bundle id was already in the ledger and nothing was written.
    pub already_imported: bool,
    pub records_imported: u64,
    pub records_blocked: u64,
    pub records_not_representable: u64,
    pub events_written: u64,
    /// The published projections of everything this import wrote.
    pub events: Vec<EventEnvelope>,
    /// Per-`(session, branch)` last sequence written, for reporting.
    pub sequences: Vec<ImportSequence>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImportSequence {
    pub session_id: String,
    pub branch_id: String,
    pub first_sequence: u64,
    pub last_sequence: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImportBundleRow {
    pub bundle_id: String,
    pub manifest_digest: String,
    pub tree_digest: String,
    pub mapping_version: String,
    pub format_version: i64,
    pub source_name: Option<String>,
    pub generated_at: Option<String>,
    pub records_seen: u64,
    pub records_imported: u64,
    pub records_blocked: u64,
    pub events_written: u64,
    pub imported_at: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImportRecordRow {
    pub bundle_id: String,
    pub record_id: String,
    pub kind: String,
    pub disposition: String,
    pub reason: Option<String>,
    pub wire_count: u64,
    pub events_written: u64,
    pub source_file: Option<String>,
    pub source_digest: Option<String>,
    pub imported_at: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ImportEventRow {
    pub bundle_id: String,
    pub record_id: String,
    pub wire_index: u32,
    pub category: String,
    pub event_id: String,
    pub session_id: String,
    pub branch_id: String,
    pub sequence: u64,
    pub source_file: Option<String>,
    pub source_digest: Option<String>,
}

pub fn ensure_schema(connection: &Connection) -> Result<(), StoreError> {
    connection
        .execute_batch(IMPORT_SCHEMA_SQL)
        .map_err(|error| classify_sqlite(&error))
}

/// Per-branch sequence allocation inside one transaction.
pub(crate) struct SequenceAllocator<'a> {
    connection: &'a Connection,
    next: std::collections::BTreeMap<(String, String), i64>,
}

impl<'a> SequenceAllocator<'a> {
    pub(crate) fn new(connection: &'a Connection) -> SequenceAllocator<'a> {
        SequenceAllocator {
            connection,
            next: std::collections::BTreeMap::new(),
        }
    }

    pub(crate) fn next(&mut self, session_id: &str, branch_id: &str) -> Result<i64, StoreError> {
        let key = (session_id.to_string(), branch_id.to_string());
        if let Some(next) = self.next.get(&key) {
            let sequence = *next;
            self.next.insert(key, sequence + 1);
            return Ok(sequence);
        }
        let current: i64 = self
            .connection
            .query_row(
                "SELECT COALESCE(MAX(sequence), 0) FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2",
                rusqlite::params![session_id, branch_id],
                |row| row.get(0),
            )
            .map_err(|error| classify_sqlite(&error))?;
        let sequence = current + 1;
        self.next.insert(key, sequence + 1);
        Ok(sequence)
    }
}

/// Inserts one event row. Shared by `append_events` (which validates first) and
/// the importer (whose gate is the frozen contract schema, see `import.rs` in
/// `pet-harness`).
pub(crate) fn insert_event_row(
    connection: &Connection,
    envelope: &EventEnvelope,
    transaction_id: &str,
) -> Result<(), StoreError> {
    let canonical = envelope
        .canonical_bytes()
        .map_err(|error| StoreError::IllegalState(error.to_string()))?;
    let row_digest = pet_kernel::canonical::sha256_digest(canonical.as_bytes());
    connection
        .execute(
            "INSERT INTO events (session_id, branch_id, sequence, event_id, category, \
             turn_id, operation_id, recorded_at, durable_at, published_at, \
             transaction_id, envelope, row_digest) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, NULL, ?10, ?11, ?12)",
            rusqlite::params![
                envelope.identity.session_id,
                envelope.identity.branch_id,
                envelope.sequence as i64,
                envelope.event_id,
                crate::recovery::category_name(envelope.category),
                envelope.identity.turn_id,
                envelope.identity.operation_id,
                envelope.recorded_at,
                envelope.watermark.durable_at,
                transaction_id,
                canonical,
                row_digest,
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(())
}

/// Runs the whole import in one transaction on the writer thread.
///
/// Returns the outcome and the new `tx_counter`. Publishing happens after the
/// commit (the caller does it in the same writer job) so a subscriber can never
/// observe a half-imported bundle.
pub(crate) fn run_import(
    connection: &mut Connection,
    batch: ImportBatch,
    tx_counter: i64,
) -> Result<(ImportOutcome, i64, Vec<ImportSequence>), StoreError> {
    let transaction = connection
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .map_err(|error| classify_sqlite(&error))?;

    let existing: Option<String> = transaction
        .query_row(
            "SELECT manifest_digest FROM import_bundles WHERE bundle_id = ?1",
            [&batch.bundle_id],
            |row| row.get(0),
        )
        .ok();
    if let Some(existing) = existing {
        if existing != batch.manifest_digest {
            return Err(StoreError::IllegalState(format!(
                "bundle {} is already imported with a different manifest digest",
                batch.bundle_id
            )));
        }
        // Idempotent re-import: nothing is written, no sequence is consumed.
        return Ok((
            ImportOutcome {
                already_imported: true,
                records_imported: 0,
                records_blocked: 0,
                records_not_representable: 0,
                events_written: 0,
                events: Vec::new(),
                sequences: Vec::new(),
            },
            tx_counter,
            Vec::new(),
        ));
    }

    let counter = tx_counter + 1;
    transaction
        .execute(
            "UPDATE meta SET value = ?1 WHERE key = 'tx_counter'",
            [counter.to_string()],
        )
        .map_err(|error| classify_sqlite(&error))?;
    let transaction_id = format!("tx-{counter}-{}", now_rfc3339_millis());
    let durable_at = now_rfc3339_millis();
    let imported_at = durable_at.clone();

    let mut records_imported = 0u64;
    let mut records_blocked = 0u64;
    let mut records_not_representable = 0u64;
    let mut written: Vec<EventEnvelope> = Vec::new();
    let mut sequences: std::collections::BTreeMap<(String, String), ImportSequence> =
        std::collections::BTreeMap::new();
    let mut allocator = SequenceAllocator::new(&transaction);

    for record in &batch.records {
        match record.disposition {
            ImportDisposition::Imported => records_imported += 1,
            ImportDisposition::Blocked => records_blocked += 1,
            ImportDisposition::NotRepresentable => records_not_representable += 1,
        }
        for (wire_index, spec) in &record.events {
            let sequence = allocator.next(&spec.identity.session_id, &spec.identity.branch_id)?;
            let envelope = EventEnvelope {
                event_id: spec.event_id.clone(),
                schema_version: pet_kernel::event::EVENTS_SCHEMA_VERSION.to_string(),
                category: spec.category,
                identity: spec.identity.clone(),
                sequence: sequence as u64,
                watermark: pet_kernel::Watermark::durable(
                    &durable_at,
                    &transaction_id,
                    FsyncScope::ProcessKill,
                ),
                recorded_at: spec.recorded_at.clone(),
                payload: spec.payload.clone(),
            };
            insert_event_row(&transaction, &envelope, &transaction_id)?;
            transaction
                .execute(
                    "INSERT INTO import_event_map (bundle_id, record_id, wire_index, category, \
                     event_id, session_id, branch_id, sequence, source_file, source_digest, \
                     imported_at) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)",
                    rusqlite::params![
                        batch.bundle_id,
                        record.record_id,
                        *wire_index as i64,
                        crate::recovery::category_name(spec.category),
                        envelope.event_id,
                        envelope.identity.session_id,
                        envelope.identity.branch_id,
                        sequence,
                        record.source_file,
                        record.source_digest,
                        imported_at,
                    ],
                )
                .map_err(|error| classify_sqlite(&error))?;
            let key = (
                envelope.identity.session_id.clone(),
                envelope.identity.branch_id.clone(),
            );
            sequences
                .entry(key)
                .and_modify(|entry| entry.last_sequence = envelope.sequence)
                .or_insert(ImportSequence {
                    session_id: envelope.identity.session_id.clone(),
                    branch_id: envelope.identity.branch_id.clone(),
                    first_sequence: envelope.sequence,
                    last_sequence: envelope.sequence,
                });
            written.push(envelope);
        }
        transaction
            .execute(
                "INSERT INTO import_records (bundle_id, record_id, kind, disposition, reason, \
                 wire_count, events_written, source_file, source_digest, imported_at) \
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
                rusqlite::params![
                    batch.bundle_id,
                    record.record_id,
                    record.kind,
                    record.disposition.as_str(),
                    record.reason,
                    record.wire_count as i64,
                    record.events.len() as i64,
                    record.source_file,
                    record.source_digest,
                    imported_at,
                ],
            )
            .map_err(|error| classify_sqlite(&error))?;
    }

    transaction
        .execute(
            "INSERT INTO import_bundles (bundle_id, manifest_digest, tree_digest, mapping_version, \
             format_version, source_name, generated_at, records_seen, records_imported, \
             records_blocked, events_written, imported_at) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
            rusqlite::params![
                batch.bundle_id,
                batch.manifest_digest,
                batch.tree_digest,
                batch.mapping_version,
                batch.format_version,
                batch.source_name,
                batch.generated_at,
                batch.records.len() as i64,
                records_imported as i64,
                records_blocked as i64,
                written.len() as i64,
                imported_at,
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    transaction
        .commit()
        .map_err(|error| classify_sqlite(&error))?;

    Ok((
        ImportOutcome {
            already_imported: false,
            records_imported,
            records_blocked,
            records_not_representable,
            events_written: written.len() as u64,
            events: written,
            sequences: sequences.into_values().collect(),
        },
        counter,
        Vec::new(),
    ))
}

pub fn bundle_row(
    connection: &Connection,
    bundle_id: &str,
) -> Result<Option<ImportBundleRow>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT bundle_id, manifest_digest, tree_digest, mapping_version, format_version, \
             source_name, generated_at, records_seen, records_imported, records_blocked, \
             events_written, imported_at FROM import_bundles WHERE bundle_id = ?1",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let mut rows = statement
        .query([bundle_id])
        .map_err(|error| classify_sqlite(&error))?;
    match rows.next().map_err(|error| classify_sqlite(&error))? {
        Some(row) => Ok(Some(ImportBundleRow {
            bundle_id: row.get(0).map_err(|error| classify_sqlite(&error))?,
            manifest_digest: row.get(1).map_err(|error| classify_sqlite(&error))?,
            tree_digest: row.get(2).map_err(|error| classify_sqlite(&error))?,
            mapping_version: row.get(3).map_err(|error| classify_sqlite(&error))?,
            format_version: row.get(4).map_err(|error| classify_sqlite(&error))?,
            source_name: row.get(5).map_err(|error| classify_sqlite(&error))?,
            generated_at: row.get(6).map_err(|error| classify_sqlite(&error))?,
            records_seen: row
                .get::<_, i64>(7)
                .map_err(|error| classify_sqlite(&error))? as u64,
            records_imported: row
                .get::<_, i64>(8)
                .map_err(|error| classify_sqlite(&error))? as u64,
            records_blocked: row
                .get::<_, i64>(9)
                .map_err(|error| classify_sqlite(&error))? as u64,
            events_written: row
                .get::<_, i64>(10)
                .map_err(|error| classify_sqlite(&error))? as u64,
            imported_at: row.get(11).map_err(|error| classify_sqlite(&error))?,
        })),
        None => Ok(None),
    }
}

pub fn records(
    connection: &Connection,
    bundle_id: &str,
) -> Result<Vec<ImportRecordRow>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT bundle_id, record_id, kind, disposition, reason, wire_count, events_written, \
             source_file, source_digest, imported_at FROM import_records \
             WHERE bundle_id = ?1 ORDER BY record_id",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([bundle_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
                row.get::<_, Option<String>>(4)?,
                row.get::<_, i64>(5)?,
                row.get::<_, i64>(6)?,
                row.get::<_, Option<String>>(7)?,
                row.get::<_, Option<String>>(8)?,
                row.get::<_, String>(9)?,
            ))
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(rows
        .into_iter()
        .map(
            |(
                bundle_id,
                record_id,
                kind,
                disposition,
                reason,
                wire_count,
                events_written,
                source_file,
                source_digest,
                imported_at,
            )| ImportRecordRow {
                bundle_id,
                record_id,
                kind,
                disposition,
                reason,
                wire_count: wire_count as u64,
                events_written: events_written as u64,
                source_file,
                source_digest,
                imported_at,
            },
        )
        .collect())
}

pub fn event_map(
    connection: &Connection,
    bundle_id: &str,
) -> Result<Vec<ImportEventRow>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT bundle_id, record_id, wire_index, category, event_id, session_id, branch_id, \
             sequence, source_file, source_digest FROM import_event_map \
             WHERE bundle_id = ?1 ORDER BY session_id, branch_id, sequence",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([bundle_id], |row| {
            Ok(ImportEventRow {
                bundle_id: row.get(0)?,
                record_id: row.get(1)?,
                wire_index: row.get::<_, i64>(2)? as u32,
                category: row.get(3)?,
                event_id: row.get(4)?,
                session_id: row.get(5)?,
                branch_id: row.get(6)?,
                sequence: row.get::<_, i64>(7)? as u64,
                source_file: row.get(8)?,
                source_digest: row.get(9)?,
            })
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(rows)
}
