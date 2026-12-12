//! The rewind ledger: one row per `(turn, operation)`, plus its retention window.
//!
//! Two responsibilities live here and nowhere else:
//!
//! * **What the ledger says about one turn** ([`facts`]). `availability` is derived
//!   from these facts, never from what a file happens to contain now: a write that
//!   crossed the execute barrier without leaving a trusted `after` is *unknown*, and
//!   seeing the old bytes afterwards is not evidence that nothing was written.
//! * **When a turn's copies may be reclaimed** ([`reclaim`]). The window is the
//!   server's `retentionSeconds` as a *time* value; the unit of reclamation is one
//!   complete turn. A turn is complete when it has a durable terminal, every
//!   operation of it has settled, none of its rows is still undecided, and no
//!   restore is using it. Anything less keeps its rows and its bytes — a pass that
//!   cannot answer those questions keeps the copy and says so.
//!
//! The two phases of a reclamation are separate on purpose: the transaction writes
//! the expiry marker, deletes the rows and records the digests it owes, and only
//! after it commits does anything remove bytes (under the same blob leases
//! `Store::prune` uses). A process killed between the two leaves the owed digests in
//! `rewind_reclaim_queue`, so the next pass finishes the job instead of leaking
//! orphan bytes.

use std::collections::BTreeMap;

use pet_kernel::event::OperationState;
use pet_kernel::time::{now_rfc3339_millis, parse_rfc3339_millis};
use pet_kernel::Identity;
use rusqlite::{params, Connection};
use serde_json::Value;

use crate::{classify_sqlite, parse_operation_state, StoreError};

/// Turns one bounded reclamation pass may retire.
pub const RECLAIM_TURNS_PER_PASS: usize = 64;
/// Blob candidates one bounded pass may queue or collect.
pub const RECLAIM_BLOBS_PER_PASS: usize = 256;

/// The expiry marker a reclaimed turn carries. It is a timestamp and nothing else:
/// no path, no body, no pre-image digest.
pub const RECLAIM_MARKER_COLUMN: &str = "rewind_reclaimed_at";

pub fn ensure_schema(connection: &Connection) -> Result<(), StoreError> {
    connection
        .execute_batch(
            "CREATE TABLE IF NOT EXISTS rewind_operations (
            profile_id TEXT NOT NULL, session_id TEXT NOT NULL, branch_id TEXT NOT NULL,
            turn_id TEXT NOT NULL, operation_id TEXT NOT NULL, document TEXT NOT NULL,
            PRIMARY KEY(profile_id, session_id, branch_id, turn_id, operation_id)
        );
        CREATE TABLE IF NOT EXISTS rewind_reclaim_queue (
            digest TEXT PRIMARY KEY, enqueued_at TEXT NOT NULL
        );",
        )
        .map_err(|error| classify_sqlite(&error))?;
    // Additive and guarded: a store created before this build keeps every row it had,
    // and an older build (which names its columns) still reads the table.
    if !has_column(connection, "turns", RECLAIM_MARKER_COLUMN)? {
        connection
            .execute_batch("ALTER TABLE turns ADD COLUMN rewind_reclaimed_at TEXT")
            .map_err(|error| classify_sqlite(&error))?;
    }
    Ok(())
}

pub(crate) fn has_column(
    connection: &Connection,
    table: &str,
    column: &str,
) -> Result<bool, StoreError> {
    let mut statement = connection
        .prepare(&format!("PRAGMA table_info({table})"))
        .map_err(|error| classify_sqlite(&error))?;
    let mut rows = statement
        .query([])
        .map_err(|error| classify_sqlite(&error))?;
    while let Some(row) = rows.next().map_err(|error| classify_sqlite(&error))? {
        let name: String = row.get(1).map_err(|error| classify_sqlite(&error))?;
        if name == column {
            return Ok(true);
        }
    }
    Ok(false)
}

pub fn save(
    connection: &Connection,
    identity: &Identity,
    document: &Value,
    prepare: bool,
) -> Result<(), StoreError> {
    let turn = identity
        .turn_id
        .as_deref()
        .ok_or_else(|| StoreError::IllegalState("rewind needs a turn".into()))?;
    let operation = identity
        .operation_id
        .as_deref()
        .ok_or_else(|| StoreError::IllegalState("rewind needs an operation".into()))?;
    // A settled row carries the moment it closed. That is one of the two facts the
    // window is measured from ("the turn settled, and every pending write closed —
    // whichever is later"), so it is written by the same statement as the content
    // and can never lag behind it.
    let text = if prepare {
        serde_json::to_string(document)
    } else {
        let mut stamped = document.clone();
        stamped["settledAt"] = Value::String(now_rfc3339_millis());
        serde_json::to_string(&stamped)
    }
    .map_err(|error| StoreError::IllegalState(error.to_string()))?;
    let sql = if prepare {
        "INSERT INTO rewind_operations (profile_id, session_id, branch_id, turn_id, operation_id, document) \
         VALUES (?1,?2,?3,?4,?5,?6)"
    } else {
        "UPDATE rewind_operations SET document=?6 WHERE profile_id=?1 AND session_id=?2 AND branch_id=?3 AND turn_id=?4 AND operation_id=?5"
    };
    let changed = connection
        .execute(
            sql,
            params![
                identity.profile_id,
                identity.session_id,
                identity.branch_id,
                turn,
                operation,
                text
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    if changed != 1 {
        return Err(StoreError::IllegalState("rewind operation missing".into()));
    }
    Ok(())
}

pub fn read(
    connection: &Connection,
    identity: &Identity,
    turn: &str,
) -> Result<Vec<Value>, StoreError> {
    let scope = Scope::of(identity);
    Ok(rows(connection, &scope, turn)?
        .into_iter()
        .map(|row| row.document)
        .collect())
}

/// The `(profile, session, branch)` a ledger row belongs to.
#[derive(Clone, Copy)]
struct Scope<'a> {
    profile_id: &'a str,
    session_id: &'a str,
    branch_id: &'a str,
}

impl<'a> Scope<'a> {
    fn of(identity: &'a Identity) -> Scope<'a> {
        Scope {
            profile_id: &identity.profile_id,
            session_id: &identity.session_id,
            branch_id: &identity.branch_id,
        }
    }
}

fn rows(
    connection: &Connection,
    scope: &Scope<'_>,
    turn: &str,
) -> Result<Vec<RewindLedgerRow>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT operation_id, document FROM rewind_operations \
             WHERE profile_id=?1 AND session_id=?2 AND branch_id=?3 AND turn_id=?4 ORDER BY rowid",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(
            params![scope.profile_id, scope.session_id, scope.branch_id, turn],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )
        .map_err(|error| classify_sqlite(&error))?;
    rows.map(|row| {
        let (operation_id, text) = row.map_err(|error| classify_sqlite(&error))?;
        let document = serde_json::from_str(&text)
            .map_err(|error| StoreError::IllegalState(error.to_string()))?;
        Ok(RewindLedgerRow {
            operation_id,
            document,
        })
    })
    .collect()
}

pub fn references(connection: &Connection, digest: &str) -> Result<bool, StoreError> {
    let mut statement = connection
        .prepare("SELECT document FROM rewind_operations WHERE instr(document, ?1)>0")
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([digest], |row| row.get::<_, String>(0))
        .map_err(|error| classify_sqlite(&error))?;
    for row in rows {
        let text = row.map_err(|error| classify_sqlite(&error))?;
        let document: Value = serde_json::from_str(&text)
            .map_err(|error| StoreError::IllegalState(error.to_string()))?;
        if crate::payload_references_digest(&document, digest) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// One ledger row: the operation it belongs to and the document it carries.
#[derive(Clone, Debug)]
pub struct RewindLedgerRow {
    pub operation_id: String,
    pub document: Value,
}

impl RewindLedgerRow {
    fn status(&self) -> &str {
        self.document["status"].as_str().unwrap_or_default()
    }

    fn settled_at(&self) -> Option<u128> {
        parse_rfc3339_millis(self.document["settledAt"].as_str()?)
    }

    fn entries(&self) -> impl Iterator<Item = &Value> {
        self.document["entries"].as_array().into_iter().flatten()
    }

    /// A settled row that still has no trusted `after` for one of its paths: the
    /// write reached the file system and left no credential that says what it wrote.
    fn settled_without_credential(&self) -> bool {
        self.status() == "settled" && self.entries().any(|entry| entry.get("after").is_none())
    }

    fn digests(&self) -> Vec<String> {
        let mut digests = Vec::new();
        for entry in self.entries() {
            for value in [&entry["before"], &entry["after"]] {
                if let Some(digest) = value["digest"].as_str() {
                    digests.push(digest.to_string());
                }
            }
        }
        digests
    }
}

/// What the ledger, the turn table and the operation table say about one turn.
#[derive(Clone, Debug, Default)]
pub struct RewindFacts {
    pub rows: Vec<RewindLedgerRow>,
    /// A `turns` row for this `(session, branch, turn)` exists.
    pub turn_found: bool,
    pub terminal_state: Option<String>,
    pub terminal_at: Option<String>,
    /// The expiry marker, when this turn's copies were already reclaimed.
    pub reclaimed_at: Option<String>,
    /// Every operation this turn recorded, with its last known state.
    pub operations: BTreeMap<String, OperationState>,
    /// Turns of the same branch that have no terminal yet — a restore of this turn
    /// is one of them, which is why they block reclamation.
    pub busy_turns: Vec<String>,
}

impl RewindFacts {
    /// Whether some write of this turn may have reached the file system.
    ///
    /// Positive evidence is required to answer `false`: a row that was never
    /// settled, or whose operation crossed the execute barrier, counts as "may have
    /// published". A row with no operation row at all counts too — the absence of a
    /// barrier record is not a record that the barrier was never crossed.
    pub fn may_have_published(&self) -> bool {
        self.rows.iter().any(|row| {
            row.status() == "prepared"
                && self
                    .operations
                    .get(&row.operation_id)
                    .map(|state| may_have_published(*state))
                    .unwrap_or(true)
        })
    }

    /// Whether the ledger proves that nothing of this turn was published.
    ///
    /// This is the only route to `no_effect`: every row is either a settled
    /// `not_started` (the tool reported it never began a side effect) or a row that
    /// never crossed the execute barrier.
    pub fn proven_unpublished(&self) -> bool {
        !self.rows.is_empty()
            && self.rows.iter().all(|row| match row.status() {
                "not_started" => true,
                "prepared" => self
                    .operations
                    .get(&row.operation_id)
                    .map(|state| !may_have_published(*state))
                    .unwrap_or(false),
                _ => false,
            })
    }

    /// A settled row with a path that has no trusted `after`.
    pub fn settled_without_credential(&self) -> bool {
        self.rows
            .iter()
            .any(RewindLedgerRow::settled_without_credential)
    }

    /// The moment this turn's copies become reclaimable, when the turn is complete.
    ///
    /// `None` is an answer, not a failure: no terminal, an operation that has not
    /// settled, an undecided publish record, an undatable row or a restore using the
    /// turn all mean "keep it and try again later".
    pub fn eligible_at(&self) -> Option<u128> {
        if self.reclaimed_at.is_some() || !self.turn_found || self.terminal_state.is_none() {
            return None;
        }
        // 起算点：源轮持久结算、且所有未决写入已关闭，两者取较晚。
        let mut at = parse_rfc3339_millis(self.terminal_at.as_deref()?)?;
        if !self.busy_turns.is_empty() {
            return None;
        }
        if self
            .operations
            .values()
            .any(|state| !settled_operation(*state))
        {
            return None;
        }
        for row in &self.rows {
            match row.status() {
                // The tool reported no side effect: nothing to keep alive, nothing
                // undecided.
                "not_started" => continue,
                "settled" => {
                    if row.settled_without_credential() {
                        return None;
                    }
                    at = at.max(row.settled_at()?);
                }
                // `prepared` or a vocabulary this build does not know: the write has
                // not closed, so the window has not started.
                _ => return None,
            }
        }
        Some(at)
    }
}

/// The operation states that mean the side effect may have reached the file system.
fn may_have_published(state: OperationState) -> bool {
    matches!(
        state,
        OperationState::Started
            | OperationState::Observed
            | OperationState::Unknown
            | OperationState::Committed
            | OperationState::Reconciled
    )
}

/// The operation states a complete turn may end in.
fn settled_operation(state: OperationState) -> bool {
    matches!(
        state,
        OperationState::None | OperationState::Committed | OperationState::Reconciled
    )
}

/// The facts about one turn, read through one connection.
pub fn facts(
    connection: &Connection,
    identity: &Identity,
    turn: &str,
) -> Result<RewindFacts, StoreError> {
    facts_at(connection, &Scope::of(identity), turn)
}

fn facts_at(
    connection: &Connection,
    scope: &Scope<'_>,
    turn: &str,
) -> Result<RewindFacts, StoreError> {
    let rows = rows(connection, scope, turn)?;
    let turn_row: Option<(Option<String>, Option<String>, Option<String>)> = connection
        .query_row(
            "SELECT terminal_state, terminal_at, rewind_reclaimed_at FROM turns \
             WHERE turn_id = ?1 AND session_id = ?2 AND branch_id = ?3",
            params![turn, scope.session_id, scope.branch_id],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .ok();
    let mut operations = BTreeMap::new();
    let mut statement = connection
        .prepare(
            "SELECT operation_id, state FROM operations \
             WHERE turn_id = ?1 AND session_id = ?2 AND branch_id = ?3",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let operation_rows = statement
        .query_map(params![turn, scope.session_id, scope.branch_id], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })
        .map_err(|error| classify_sqlite(&error))?;
    for row in operation_rows {
        let (operation_id, state) = row.map_err(|error| classify_sqlite(&error))?;
        operations.insert(operation_id, parse_operation_state(&state)?);
    }
    let mut statement = connection
        .prepare(
            "SELECT turn_id FROM turns WHERE session_id = ?1 AND branch_id = ?2 \
             AND terminal_state IS NULL AND turn_id <> ?3",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let busy_turns = statement
        .query_map(params![scope.session_id, scope.branch_id, turn], |row| {
            row.get::<_, String>(0)
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    let turn_found = turn_row.is_some();
    let (terminal_state, terminal_at, reclaimed_at) = match turn_row {
        Some((state, at, reclaimed)) => (state, at, reclaimed),
        None => (None, None, None),
    };
    Ok(RewindFacts {
        rows,
        turn_found,
        terminal_state,
        terminal_at,
        reclaimed_at,
        operations,
        busy_turns,
    })
}

/// What one reclamation pass committed.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ReclaimPlan {
    pub turns: Vec<String>,
    pub rows: u64,
    pub digests: Vec<String>,
    pub pending: bool,
}

/// Commits the reclamation of every complete turn that is past the window.
///
/// The marker, the row delete and the owed digests land in one transaction; bytes
/// are removed by the caller afterwards (`Store::rewind_collect_pending_blobs`).
pub fn reclaim(
    connection: &mut Connection,
    retention_seconds: u64,
    now_millis: u128,
) -> Result<ReclaimPlan, StoreError> {
    let candidates = candidates(connection, RECLAIM_TURNS_PER_PASS)?;
    let mut plan = ReclaimPlan {
        pending: candidates.len() >= RECLAIM_TURNS_PER_PASS,
        ..ReclaimPlan::default()
    };
    if candidates.is_empty() {
        return Ok(plan);
    }
    let window = retention_seconds as u128 * 1000;
    let marker = pet_kernel::time::format_rfc3339_millis(now_millis);
    let transaction = connection
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .map_err(|error| classify_sqlite(&error))?;
    for (turn, session_id, branch_id, profile_id) in candidates {
        let scope = Scope {
            profile_id: &profile_id,
            session_id: &session_id,
            branch_id: &branch_id,
        };
        let facts = facts_at(&transaction, &scope, &turn)?;
        let Some(eligible_at) = facts.eligible_at() else {
            continue;
        };
        if now_millis < eligible_at + window {
            continue;
        }
        transaction
            .execute(
                "UPDATE turns SET rewind_reclaimed_at = ?1 WHERE turn_id = ?2 \
                 AND session_id = ?3 AND branch_id = ?4",
                params![marker, turn, session_id, branch_id],
            )
            .map_err(|error| classify_sqlite(&error))?;
        plan.rows += transaction
            .execute(
                "DELETE FROM rewind_operations WHERE profile_id = ?1 AND session_id = ?2 \
                 AND branch_id = ?3 AND turn_id = ?4",
                params![profile_id, session_id, branch_id, turn],
            )
            .map_err(|error| classify_sqlite(&error))? as u64;
        for row in &facts.rows {
            for digest in row.digests() {
                if plan.digests.len() >= RECLAIM_BLOBS_PER_PASS {
                    plan.pending = true;
                    break;
                }
                if plan.digests.contains(&digest) {
                    continue;
                }
                transaction
                    .execute(
                        "INSERT OR IGNORE INTO rewind_reclaim_queue (digest, enqueued_at) \
                         VALUES (?1, ?2)",
                        params![digest, marker],
                    )
                    .map_err(|error| classify_sqlite(&error))?;
                plan.digests.push(digest);
            }
        }
        plan.turns.push(turn);
    }
    transaction
        .commit()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(plan)
}

type Candidate = (String, String, String, String);

fn candidates(connection: &Connection, limit: usize) -> Result<Vec<Candidate>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT t.turn_id, t.session_id, t.branch_id, r.profile_id FROM turns t \
             JOIN rewind_operations r ON r.turn_id = t.turn_id \
               AND r.session_id = t.session_id AND r.branch_id = t.branch_id \
             WHERE t.terminal_state IS NOT NULL AND t.terminal_at IS NOT NULL \
               AND t.rewind_reclaimed_at IS NULL \
             GROUP BY t.turn_id, t.session_id, t.branch_id, r.profile_id \
             ORDER BY t.terminal_at LIMIT ?1",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([limit as i64], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
        })
        .map_err(|error| classify_sqlite(&error))?;
    rows.collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))
}

/// The owed digests, oldest first, bounded.
pub fn pending_blobs(connection: &Connection, limit: usize) -> Result<Vec<String>, StoreError> {
    let mut statement = connection
        .prepare("SELECT digest FROM rewind_reclaim_queue ORDER BY enqueued_at, digest LIMIT ?1")
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([limit as i64], |row| row.get::<_, String>(0))
        .map_err(|error| classify_sqlite(&error))?;
    rows.collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))
}

/// Drops the queue entries whose bytes are settled: deleted, already absent, or
/// proven still referenced. A digest whose probe could not answer stays queued.
pub fn clear_pending(connection: &Connection, digests: &[String]) -> Result<(), StoreError> {
    for digest in digests {
        connection
            .execute(
                "DELETE FROM rewind_reclaim_queue WHERE digest = ?1",
                [digest],
            )
            .map_err(|error| classify_sqlite(&error))?;
    }
    Ok(())
}

/// What one reclamation pass did, as the store reports it.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct RewindReclaimOutcome {
    /// Turns whose copies were retired by this pass.
    pub reclaimed_turns: u64,
    /// Ledger rows this pass deleted.
    pub reclaimed_rows: u64,
    /// Owed blobs this pass removed from disk.
    pub pruned_blobs: u64,
    /// Owed blobs deliberately kept: still referenced, already absent, or a probe
    /// that could not answer.
    pub kept_blobs: u64,
    /// More eligible turns remain; run another pass at the next settlement point.
    pub pending: bool,
}

impl From<ReclaimPlan> for RewindReclaimOutcome {
    fn from(plan: ReclaimPlan) -> RewindReclaimOutcome {
        RewindReclaimOutcome {
            reclaimed_turns: plan.turns.len() as u64,
            reclaimed_rows: plan.rows,
            pruned_blobs: 0,
            kept_blobs: 0,
            pending: plan.pending,
        }
    }
}
