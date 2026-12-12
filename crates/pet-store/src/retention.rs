//! Policy retention of the event log (`contracts/ipc-v1.md` §8, §9.1).
//!
//! The limit family advertises `retentionEvents` / `retentionSeconds` to every
//! client in `hello`, so the store owes those two numbers a real consumer. This
//! module is that consumer, and it is deliberately narrow:
//!
//! * **Only what is provably settled may go.** A record is eligible when it is
//!   published (durable-but-unpublished belongs to a request in flight), its
//!   sequence is above the branch floor and below the branch's newest turn, and its
//!   turn is either absent or terminal. Everything else stays, because "the policy
//!   said so" is not a reason to drop a record recovery still needs.
//! * **The floor is a fact, not an inference.** What was removed is written to
//!   `retention_floors` in the same transaction as the delete, so sequence
//!   allocation, open-time gap detection and cursor refusals keep working across a
//!   restart and after a total prune of a branch.
//! * **One pass is bounded.** A pass removes at most `max_rows_per_pass` rows and
//!   reports whether more remains, so retention can never become an unbounded scan
//!   inside a turn's settling path. The caller runs another pass at the next
//!   settling point, which is the shape dim's scheduler retention uses (`prune`
//!   returns "expired records remain" so the timer runs it again).
//! * **The pass runs on the single writer**, so it can never delete a row an append
//!   is committing, and two passes can never interleave.
//! * **Collection is ordered against readers.** `Store::prune` claims each digest it
//!   wants to collect and `Store::read_referenced_blob` holds a read lease on the
//!   digest it is serving, so a read that has already passed its reference check
//!   cannot have the bytes removed under it — the collection waits, or the read is
//!   answered from the post-collection log as `Unreferenced`.
//!
//! Upstream references this follows:
//!
//! * dim `crates/dim-agent-scheduler/src/engine.rs:368-479` — `prune` keeps every
//!   active run, the newest `RETAINED_TERMINAL_RUNS` terminal runs per job, and the
//!   launch record of any session a kept run still references; a failed delete keeps
//!   the records so the next pass retries. `tests/retention_flow.rs:111` is the test
//!   shape `tests/retention.rs` adapts: seed past the cap, force a pass, read the
//!   store itself, assert the newest survive and the oldest are gone.
//! * dsh `packages/session/session-format-v0-to-v1/src/dispositions.ts:54` — a prune
//!   is recorded next to the records it removes (shadowed sequence numbers) instead
//!   of leaving a silent gap. Our floor row is the same idea for a log whose records
//!   really do leave the file.
//! * dsh `packages/api/terminal-controller/src/retention.ts` — reaping follows a
//!   positive "idle" observation only; busy and unknown work is protected for
//!   arbitrarily many deadlines. The non-terminal-turn rule below is that rule
//!   applied to turns.

use rusqlite::{Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::error::{classify_sqlite, StoreError};
use pet_kernel::canonical::is_digest;
use pet_kernel::time::{format_rfc3339_millis, now_rfc3339_millis};

/// What the retention window promises, in the units the contract advertises.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RetentionPolicy {
    /// `retentionEvents`: the newest N published events of each `(session, branch)`
    /// survive.
    pub max_events_per_branch: u64,
    /// `retentionSeconds`: records older than this are eligible regardless of count.
    pub max_age_seconds: u64,
    /// Rows one pass may remove. Not a contract field: it is how a 100 000-event
    /// window stays a bounded amount of work per settling point.
    pub max_rows_per_pass: u64,
}

impl RetentionPolicy {
    /// The default per-pass bound: a few hundred deletes plus their blob probes.
    pub const DEFAULT_ROWS_PER_PASS: u64 = 512;

    pub fn from_limits(retention_events: u64, retention_seconds: u64) -> RetentionPolicy {
        RetentionPolicy {
            // A window of zero would mean "delete everything as soon as it settles",
            // which is data loss rather than a retention policy.
            max_events_per_branch: retention_events.max(1),
            max_age_seconds: retention_seconds,
            max_rows_per_pass: RetentionPolicy::DEFAULT_ROWS_PER_PASS,
        }
    }

    pub fn with_rows_per_pass(mut self, rows: u64) -> RetentionPolicy {
        self.max_rows_per_pass = rows.max(1);
        self
    }

    pub fn as_json(&self) -> Value {
        json!({
            "retentionEvents": self.max_events_per_branch,
            "retentionSeconds": self.max_age_seconds,
            "maxRowsPerPass": self.max_rows_per_pass,
        })
    }
}

/// What one pass did. Every number describes this pass only.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PruneOutcome {
    /// Rows deleted by this pass.
    pub pruned_rows: u64,
    /// Blobs deleted because nothing referenced them any more.
    pub pruned_blobs: u64,
    /// Blobs deliberately kept: still referenced, already absent, or a probe that
    /// could not answer. A probe that cannot answer never authorises a delete.
    pub kept_blobs: u64,
    /// Import-ledger rows removed together with the events they named.
    ///
    /// A mapping row whose target no longer exists is a dangling pointer, so it leaves
    /// in the same transaction. Receipt and turn rows are deliberately *not* touched:
    /// they name what happened (`admitted_event_id`, `terminal_event_id`), they are not
    /// joins, and deleting them would make a re-submit look un-admitted.
    pub pruned_import_refs: u64,
    /// More eligible rows remain; the caller should run another pass.
    pub pending: bool,
    /// Rewind turns whose copies this pass retired.
    pub reclaimed_turns: u64,
    /// Rewind ledger rows this pass deleted.
    pub reclaimed_rewind_rows: u64,
    /// The `recovery_audit` row this pass wrote (0 when nothing was removed).
    pub audit_id: i64,
    /// Per-branch floor after the pass, ascending by `(session, branch)`.
    pub branches: Vec<BranchPrune>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BranchPrune {
    pub session_id: String,
    pub branch_id: String,
    pub pruned_rows: u64,
    pub floor_sequence: u64,
}

/// The audit kind a policy prune writes. The name comes from
/// `contracts/fixtures/ipc/cursor-epoch.json::retentionPolicy.auditRecordKind`.
pub const PRUNE_AUDIT_KIND: &str = "log_pruned";

/// A `u64` sequence as a SQLite integer. `u64::MAX` means "no live turn", and binding
/// it directly would wrap to -1 and compare as "nothing is above this".
fn bindable(value: u64) -> i64 {
    value.min(i64::MAX as u64) as i64
}

/// The floor a branch has been pruned through (`0` = never pruned).
pub fn read_floor(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
) -> Result<u64, StoreError> {
    connection
        .query_row(
            "SELECT floor_sequence FROM retention_floors WHERE session_id=?1 AND branch_id=?2",
            rusqlite::params![session_id, branch_id],
            |row| row.get(0),
        )
        .optional()
        .map(|floor| floor.unwrap_or(0))
        .map_err(|error| classify_sqlite(&error))
}

/// Every floor in the store, for open-time gap detection.
pub fn read_floors(connection: &Connection) -> Result<Vec<(String, String, u64)>, StoreError> {
    let mut statement = match connection
        .prepare("SELECT session_id, branch_id, floor_sequence FROM retention_floors")
    {
        Ok(statement) => statement,
        // A store opened by a build that predates this table has no floors to report.
        // `Store::open` creates it before recovery runs, so this is only reachable
        // from a caller that hand-built a connection.
        Err(_) => return Ok(Vec::new()),
    };
    let rows = statement
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, i64>(2)?,
            ))
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(rows
        .into_iter()
        .map(|(session, branch, floor)| (session, branch, floor.max(0) as u64))
        .collect())
}

/// How far a branch's log has been collected, as a read side sees it.
///
/// The floor row is written in the same transaction as the delete, so this can never
/// describe less than the store has already removed: `floor_sequence` is the newest
/// sequence that left, `total_pruned_rows` is how many rows left to get there, and
/// `audit_id` names the `log_pruned` entry that recorded the policy responsible.
/// Without it a reader would have to explain a `sequence` hole by guesswork.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RetentionWatermark {
    pub session_id: String,
    pub branch_id: String,
    /// The newest sequence the policy pass removed (`0` = nothing removed yet).
    pub floor_sequence: u64,
    /// Rows removed from this branch across every pass.
    pub total_pruned_rows: u64,
    /// When the last pass that removed something committed.
    pub pruned_at: String,
    /// That pass's `log_pruned` audit row (`0` when it recorded none).
    pub audit_id: i64,
    /// The policy in force when the floor last moved.
    pub policy: Value,
}

/// The collection watermark of one branch, or `None` when it was never pruned.
pub fn read_watermark(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
) -> Result<Option<RetentionWatermark>, StoreError> {
    let row: Option<(i64, i64, String, Option<i64>, String)> = connection
        .query_row(
            "SELECT floor_sequence, pruned_rows, pruned_at, audit_id, policy \
             FROM retention_floors WHERE session_id = ?1 AND branch_id = ?2",
            rusqlite::params![session_id, branch_id],
            |row| {
                Ok((
                    row.get(0)?,
                    row.get(1)?,
                    row.get(2)?,
                    row.get(3)?,
                    row.get(4)?,
                ))
            },
        )
        // Same shape as `read_floor`: no row and no table both mean "never pruned".
        .ok();
    Ok(row.map(
        |(floor, pruned, pruned_at, audit_id, policy)| RetentionWatermark {
            session_id: session_id.to_string(),
            branch_id: branch_id.to_string(),
            floor_sequence: floor.max(0) as u64,
            total_pruned_rows: pruned.max(0) as u64,
            pruned_at,
            audit_id: audit_id.unwrap_or(0),
            policy: serde_json::from_str(&policy).unwrap_or(Value::Null),
        },
    ))
}

/// Rows this pass removed, plus their envelopes so blob collection can run outside
/// the writer thread (the reader connection owns the reference probe).
pub struct PrunePass {
    pub outcome: PruneOutcome,
    pub envelopes: Vec<String>,
}

/// One bounded retention pass. Runs on the writer thread; see the module docs.
///
/// `now_millis` is threaded in rather than read here so the same pass can be checked
/// at its boundary without waiting for it (the caller passes the wall clock).
pub fn prune(
    connection: &mut Connection,
    policy: RetentionPolicy,
    now_millis: u128,
) -> Result<PrunePass, StoreError> {
    let cutoff =
        format_rfc3339_millis(now_millis.saturating_sub(policy.max_age_seconds as u128 * 1000));
    let branches = branch_candidates(connection)?;
    let mut outcome = PruneOutcome::default();
    let mut envelopes: Vec<String> = Vec::new();
    let mut budget = policy.max_rows_per_pass;

    let mut last_audit = 0i64;
    for branch in &branches {
        if budget == 0 {
            break;
        }
        let Some(deleted) = prune_branch(connection, branch, &policy, &cutoff, budget)? else {
            continue;
        };
        outcome.pruned_rows += deleted.rows;
        outcome.pruned_import_refs += deleted.import_refs;
        budget -= deleted.rows;
        envelopes.extend(deleted.envelopes);
        last_audit = deleted.audit_id;
        outcome.branches.push(BranchPrune {
            session_id: branch.session_id.clone(),
            branch_id: branch.branch_id.clone(),
            pruned_rows: deleted.rows,
            floor_sequence: deleted.through,
        });
    }
    outcome.audit_id = last_audit;

    // Answer "is another pass owed" from the data that is left, not from the budget:
    // a branch can be over its cap with every remaining candidate protected, which is
    // a settled state rather than a pending one.
    outcome.pending = if budget == 0 {
        has_eligible(connection, &policy, &cutoff)?
    } else {
        false
    };
    Ok(PrunePass { outcome, envelopes })
}

struct BranchCandidate {
    session_id: String,
    branch_id: String,
    floor: u64,
    fork_anchor_ids: Vec<String>,
    /// The newest `context_compaction` event id of this branch (empty when none): the
    /// one record context assembly may still read by category, so it is never pruned.
    keep_event_id: String,
    /// Published rows above the floor — the size the run of this branch is measured by.
    live: u64,
    protected_from: u64,
    has_fork: bool,
}

fn branch_candidates(connection: &Connection) -> Result<Vec<BranchCandidate>, StoreError> {
    let floors: std::collections::BTreeMap<(String, String), u64> = read_floors(connection)?
        .into_iter()
        .map(|(session, branch, floor)| ((session, branch), floor))
        .collect();
    let mut statement = connection
        .prepare(
            "SELECT session_id, branch_id, COUNT(*) FROM events \
             WHERE published_at IS NOT NULL GROUP BY session_id, branch_id \
             ORDER BY session_id, branch_id",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, i64>(2)?,
            ))
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for (session_id, branch_id, live) in rows {
        let floor = floors
            .get(&(session_id.clone(), branch_id.clone()))
            .copied()
            .unwrap_or(0);
        // `live` is the number of rows that exist now, not the number the branch has
        // ever had: pruned rows are gone from `events`, so subtracting the floor here
        // would count every earlier deletion a second time and stop the pass short.
        let live = live.max(0) as u64;
        let protected_from = protected_from(connection, &session_id, &branch_id)?;
        let has_fork = has_fork(connection, &session_id, &branch_id)?;
        let fork_anchor_ids = fork_anchor_ids(connection, &session_id, &branch_id)?;
        let keep_event_id = newest_compaction(connection, &session_id, &branch_id)?;
        out.push(BranchCandidate {
            session_id,
            branch_id,
            floor,
            fork_anchor_ids,
            live,
            protected_from,
            has_fork,
            keep_event_id,
        });
    }
    Ok(out)
}

/// The newest `context_compaction` event of a branch, or an empty string.
///
/// It is the one eligible record a *later* turn still reads on purpose: once the folded
/// range falls out of the recent-events window, assembly looks this record up by
/// category to recover the summary. Empty means the branch never compacted and nothing
/// needs protecting.
fn newest_compaction(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
) -> Result<String, StoreError> {
    let event_id: Option<String> = connection
        .query_row(
            "SELECT event_id FROM events WHERE session_id = ?1 AND branch_id = ?2 \
             AND category = 'context_compaction' ORDER BY sequence DESC LIMIT 1",
            rusqlite::params![session_id, branch_id],
            |row| row.get(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if event_id.is_some() {
        return Ok(event_id.unwrap_or_default());
    }
    let event_id: Option<String> = connection.query_row(
        "SELECT event_id FROM events WHERE session_id=?1 AND branch_id=?2
         AND category='branch' AND published_at IS NOT NULL
         AND json_extract(envelope,'$.payload.reason') IN ('undo','retry') ORDER BY sequence DESC LIMIT 1",
        rusqlite::params![session_id, branch_id], |row| row.get(0),
    ).optional().map_err(|error| classify_sqlite(&error))?;
    Ok(event_id.unwrap_or_default())
}

/// The first sequence owned by a turn that has not reached a terminal.
///
/// Nothing at or above it is eligible, so a turn that is still running (or one a
/// crash left unsettled) keeps every record it has, even when the branch is far past
/// its window. `u64::MAX` when every turn is settled — there is then no live work to
/// protect. The rule is deliberately about *turns*, not about "the newest turn": the
/// last turn of a branch is usually settled, and protecting it forever would mean a
/// single-turn branch could never be pruned at all.
fn fork_anchor_ids(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
) -> Result<Vec<String>, StoreError> {
    let mut statement = connection.prepare(
        "SELECT json_extract(envelope,'$.payload.anchorEventId') FROM events WHERE session_id=?1
         AND branch_id=?2 AND category='branch' AND published_at IS NOT NULL
         AND json_extract(envelope,'$.payload.reason') IN ('undo','retry')
         AND json_extract(envelope,'$.payload.parentBranchId')=?2"
    ).map_err(|error| classify_sqlite(&error))?;
    let anchors = statement
        .query_map(rusqlite::params![session_id, branch_id], |row| row.get(0))
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|error| classify_sqlite(&error));
    anchors
}

fn has_fork(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
) -> Result<bool, StoreError> {
    connection.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE session_id=?1 AND branch_id=?2 AND category='branch'
         AND published_at IS NOT NULL AND json_extract(envelope,'$.payload.reason') IN ('undo','retry'))",
        rusqlite::params![session_id, branch_id], |row| row.get(0),
    ).map_err(|error| classify_sqlite(&error))
}

fn protected_from(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
) -> Result<u64, StoreError> {
    let has_fork = has_fork(connection, session_id, branch_id)?;
    if has_fork {
        return Ok(1);
    }
    let first: Option<i64> = connection
        .query_row(
            "SELECT MIN(sequence) FROM events \
             WHERE session_id = ?1 AND branch_id = ?2 AND turn_id IS NOT NULL \
               AND turn_id IN (SELECT turn_id FROM turns WHERE terminal_state IS NULL)",
            rusqlite::params![session_id, branch_id],
            |row| row.get(0),
        )
        .ok()
        .flatten();
    Ok(first.map(|value| value.max(0) as u64).unwrap_or(u64::MAX))
}

/// The eligibility predicate, as SQL over `events`. Every clause is a protection that
/// has to be there for a restart or a live reader to stay correct:
///
/// * `published_at IS NOT NULL` — an unpublished record belongs to a committing batch.
/// * `sequence > :floor` — already-pruned history is not counted twice.
/// * `sequence < :protected_from` — nothing owned by a live turn is touched.
/// * the `turns` subquery — a turn that has not reached a terminal is still owed, even
///   when it somehow sits below `:protected_from`.
/// * `event_id <> :keep_event` — the newest `context_compaction` record stays. Context
///   assembly reads that one record *by category* because its sequence has long fallen
///   out of any recent-events window (`pet-loop/src/lib.rs:1340`), so pruning it would
///   silently drop the summary the prompt rests on: exactly the "prune broke a live
///   turn" failure this pass must not have.
const ELIGIBLE_SQL: &str = "published_at IS NOT NULL AND sequence > :floor \
     AND sequence < :protected_from \
     AND event_id <> :keep_event \
     AND NOT (category = 'branch' AND COALESCE(json_extract(envelope,'$.payload.reason'), '') IN ('undo','retry')) \
     AND (turn_id IS NULL OR turn_id NOT IN \
          (SELECT turn_id FROM turns WHERE terminal_state IS NULL))";

fn prune_branch(
    connection: &mut Connection,
    branch: &BranchCandidate,
    policy: &RetentionPolicy,
    cutoff: &str,
    budget: u64,
) -> Result<Option<BranchDelete>, StoreError> {
    let over_cap = branch.live.saturating_sub(policy.max_events_per_branch) as i64;
    let aged: i64 = connection
        .query_row(
            &format!(
                "SELECT COUNT(*) FROM events WHERE session_id = :session AND branch_id = :branch \
                 AND {ELIGIBLE_SQL} AND recorded_at < :cutoff"
            ),
            rusqlite::named_params! {
                ":session": branch.session_id,
                ":branch": branch.branch_id,
                ":floor": branch.floor as i64,
                ":protected_from": bindable(branch.protected_from),
                ":cutoff": cutoff,
                ":keep_event": branch.keep_event_id,
            },
            |row| row.get(0),
        )
        .map_err(|error| classify_sqlite(&error))?;
    if over_cap <= 0 && aged <= 0 {
        return Ok(None);
    }
    if branch.has_fork && branch.floor == 0 && !branch.fork_anchor_ids.is_empty() {
        let placeholders = std::iter::repeat_n("?", branch.fork_anchor_ids.len())
            .collect::<Vec<_>>()
            .join(",");
        let claimed: i64 = connection.query_row(
            &format!("SELECT COUNT(*) FROM events WHERE session_id=?1 AND branch_id=?2 AND event_id IN ({placeholders})"),
            rusqlite::params_from_iter(std::iter::once(&branch.session_id as &dyn rusqlite::ToSql)
                .chain(std::iter::once(&branch.branch_id as &dyn rusqlite::ToSql))
                .chain(branch.fork_anchor_ids.iter().map(|value| value as &dyn rusqlite::ToSql))),
            |row| row.get(0),
        ).map_err(|error| classify_sqlite(&error))?;
        if claimed < branch.fork_anchor_ids.len() as i64 {
            return Ok(None);
        }
    }
    // Age first: an aged row is owed regardless of how full the branch is. When only
    // the cap is violated, take the oldest overflow so the newest `retentionEvents`
    // are exactly what survives.
    let by_age = aged >= over_cap;
    let take = (if by_age { aged } else { over_cap })
        .min(budget as i64)
        .min(policy.max_rows_per_pass as i64);
    if take <= 0 {
        return Ok(None);
    }
    let sql_age = format!(
        "SELECT row_id, sequence, envelope, event_id FROM events \
         WHERE session_id = :session AND branch_id = :branch AND {ELIGIBLE_SQL} \
           AND recorded_at < :cutoff ORDER BY sequence LIMIT :take"
    );
    let sql_cap = format!(
        "SELECT row_id, sequence, envelope, event_id FROM events \
         WHERE session_id = :session AND branch_id = :branch AND {ELIGIBLE_SQL} \
         ORDER BY sequence LIMIT :take"
    );
    let to_row = |row: &rusqlite::Row<'_>| {
        Ok((
            row.get::<_, i64>(0)?,
            row.get::<_, i64>(1)?,
            row.get::<_, String>(2)?,
            row.get::<_, String>(3)?,
        ))
    };
    // Two binds rather than one superset: rusqlite rejects a name a statement does not
    // use, and silently dropping a clause to make one bind set fit would be worse.
    let rows = if by_age {
        let mut prepared = connection
            .prepare(&sql_age)
            .map_err(|error| classify_sqlite(&error))?;
        let rows = prepared
            .query_map(
                rusqlite::named_params! {
                    ":session": branch.session_id,
                    ":branch": branch.branch_id,
                    ":floor": branch.floor as i64,
                    ":protected_from": bindable(branch.protected_from),
                    ":keep_event": branch.keep_event_id,
                    ":cutoff": cutoff,
                    ":take": take,
                },
                to_row,
            )
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        rows
    } else {
        let mut prepared = connection
            .prepare(&sql_cap)
            .map_err(|error| classify_sqlite(&error))?;
        let rows = prepared
            .query_map(
                rusqlite::named_params! {
                    ":session": branch.session_id,
                    ":branch": branch.branch_id,
                    ":floor": branch.floor as i64,
                    ":protected_from": bindable(branch.protected_from),
                    ":keep_event": branch.keep_event_id,
                    ":take": take,
                },
                to_row,
            )
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        rows
    };
    if rows.is_empty() {
        return Ok(None);
    }
    let deleted = rows.len() as u64;
    let through = rows
        .last()
        .map(|(_, sequence, _, _)| *sequence)
        .unwrap_or(0) as u64;
    // One transaction for the whole per-branch action: the rows, their import-mapping
    // rows, the floor AND the audit entry. Committing the delete on its own would leave
    // a window where the head is gone but the floor is not — and a store whose head is
    // missing with no floor to explain it is, correctly, read as mid-log corruption on
    // the next open (`recovery::detect_gaps`). The floor makes the deletion legible, so
    // it may never lag behind it.
    let transaction = connection
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .map_err(|error| classify_sqlite(&error))?;
    let mut import_refs = 0u64;
    for (row_id, _, _, event_id) in &rows {
        transaction
            .execute("DELETE FROM events WHERE row_id = ?1", [row_id])
            .map_err(|error| classify_sqlite(&error))?;
        // The import ledger is a *mapping*: a row whose target is gone points at
        // nothing. Removing it here keeps "everything the store names, the store has"
        // true without touching the receipt/turn provenance columns, which name events
        // rather than join to them.
        import_refs += transaction
            .execute(
                "DELETE FROM import_event_map WHERE event_id = ?1",
                [event_id],
            )
            .map_err(|error| classify_sqlite(&error))? as u64;
    }
    let branch_prune = BranchPrune {
        session_id: branch.session_id.clone(),
        branch_id: branch.branch_id.clone(),
        pruned_rows: deleted,
        floor_sequence: through,
    };
    let detail = json!({
        "policy": policy.as_json(),
        "sessionId": branch.session_id,
        "branchId": branch.branch_id,
        "prunedRows": deleted,
        "prunedImportRefs": import_refs,
        "floorSequence": through,
        "reason": "policy_retention",
    });
    let audit_id = record_prune_audit(&transaction, &detail)?;
    write_floor(&transaction, &branch_prune, *policy, audit_id)?;
    transaction
        .commit()
        .map_err(|error| classify_sqlite(&error))?;
    let envelopes = rows.into_iter().map(|(_, _, text, _)| text).collect();
    Ok(Some(BranchDelete {
        rows: deleted,
        through,
        envelopes,
        import_refs,
        audit_id,
    }))
}

/// What one branch's delete removed (rows, new floor, envelopes, import refs).
struct BranchDelete {
    rows: u64,
    through: u64,
    envelopes: Vec<String>,
    import_refs: u64,
    audit_id: i64,
}

fn write_floor(
    connection: &Connection,
    branch: &BranchPrune,
    policy: RetentionPolicy,
    audit_id: i64,
) -> Result<(), StoreError> {
    connection
        .execute(
            "INSERT INTO retention_floors \
               (session_id, branch_id, floor_sequence, pruned_rows, pruned_at, audit_id, policy) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7) \
             ON CONFLICT(session_id, branch_id) DO UPDATE SET \
               floor_sequence = MAX(retention_floors.floor_sequence, excluded.floor_sequence), \
               pruned_rows = retention_floors.pruned_rows + excluded.pruned_rows, \
               pruned_at = excluded.pruned_at, \
               audit_id = excluded.audit_id, \
               policy = excluded.policy",
            rusqlite::params![
                branch.session_id,
                branch.branch_id,
                branch.floor_sequence as i64,
                branch.pruned_rows as i64,
                now_rfc3339_millis(),
                audit_id,
                serde_json::to_string(&policy.as_json()).unwrap_or_default(),
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(())
}

fn record_prune_audit(connection: &Connection, detail: &Value) -> Result<i64, StoreError> {
    crate::recovery::record_audit(connection, PRUNE_AUDIT_KIND, detail)?;
    Ok(connection.last_insert_rowid())
}

/// Whether any row is still eligible. Used only to answer "is another pass owed",
/// never to decide what to delete.
fn has_eligible(
    connection: &Connection,
    policy: &RetentionPolicy,
    cutoff: &str,
) -> Result<bool, StoreError> {
    for branch in branch_candidates(connection)? {
        let over_cap = branch.live > policy.max_events_per_branch;
        // Two statements and two binds: rusqlite rejects a name a statement does not use,
        // and a pass that cannot answer "is more owed" must not guess.
        let count: i64 = if over_cap {
            connection
                .query_row(
                    &format!(
                        "SELECT COUNT(*) FROM events WHERE session_id = :session \
                         AND branch_id = :branch AND {ELIGIBLE_SQL}"
                    ),
                    rusqlite::named_params! {
                        ":session": branch.session_id,
                        ":branch": branch.branch_id,
                        ":floor": branch.floor as i64,
                        ":protected_from": bindable(branch.protected_from),
                        ":keep_event": branch.keep_event_id,
                    },
                    |row| row.get(0),
                )
                .map_err(|error| classify_sqlite(&error))?
        } else {
            connection
                .query_row(
                    &format!(
                        "SELECT COUNT(*) FROM events WHERE session_id = :session \
                         AND branch_id = :branch AND {ELIGIBLE_SQL} AND recorded_at < :cutoff"
                    ),
                    rusqlite::named_params! {
                        ":session": branch.session_id,
                        ":branch": branch.branch_id,
                        ":floor": branch.floor as i64,
                        ":protected_from": bindable(branch.protected_from),
                        ":keep_event": branch.keep_event_id,
                        ":cutoff": cutoff,
                    },
                    |row| row.get(0),
                )
                .map_err(|error| classify_sqlite(&error))?
        };
        if count > 0 {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Every `sha256:<hex>` a deleted envelope mentions, for blob collection.
///
/// A payload counts as a reference only when an object holds both `digest` and
/// `blobId` — the same rule `Store::blob_is_referenced` applies, so collection can
/// never delete bytes a surviving record still points at.
pub fn referenced_digests(envelopes: &[String]) -> Vec<String> {
    let mut digests: Vec<String> = Vec::new();
    for text in envelopes {
        let Ok(value) = serde_json::from_str::<Value>(text) else {
            continue;
        };
        collect_digests(&value, &mut digests);
    }
    digests.sort();
    digests.dedup();
    digests
}

fn collect_digests(value: &Value, out: &mut Vec<String>) {
    match value {
        Value::Object(map) => {
            let digest = map.get("digest").and_then(Value::as_str);
            let blob_id = map.get("blobId").and_then(Value::as_str);
            if let (Some(digest), Some(_)) = (digest, blob_id) {
                if is_digest(digest) {
                    out.push(digest.to_string());
                }
            }
            for child in map.values() {
                collect_digests(child, out);
            }
        }
        Value::Array(items) => {
            for item in items {
                collect_digests(item, out);
            }
        }
        _ => {}
    }
}
