use rusqlite::{params, Connection, OptionalExtension};
use serde::Serialize;

use super::{MAX_BINDINGS, MAX_RECEIPTS};

pub(super) const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS schedule_projection_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), generation INTEGER NOT NULL
);
INSERT OR IGNORE INTO schedule_projection_state VALUES (1, 0);
CREATE TABLE IF NOT EXISTS schedule_binding_lifecycle (
    token_digest TEXT PRIMARY KEY, one_shot INTEGER NOT NULL DEFAULT 0,
    occurrence_floor TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS schedule_cancel_source (
    task_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, branch_id TEXT NOT NULL,
    turn_id TEXT NOT NULL, operation_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS schedule_receipt_retention ON schedule_receipt(phase, planned_at, source_event_id);
CREATE TABLE IF NOT EXISTS schedule_receipt_confirmation (
    token_digest TEXT NOT NULL, source_event_id TEXT NOT NULL, digest TEXT NOT NULL,
    task_id TEXT NOT NULL, phase TEXT NOT NULL,
    PRIMARY KEY(token_digest, source_event_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS schedule_confirmation_task ON schedule_receipt_confirmation(task_id, phase);
CREATE INDEX IF NOT EXISTS schedule_confirmation_phase ON schedule_receipt_confirmation(token_digest, phase);
"#;

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Capacity {
    generation: i64,
    receipt_slots: i64,
    binding_slots: i64,
    legacy_unresolved_bindings: i64,
}

pub(super) fn facts(db: &Connection) -> rusqlite::Result<Capacity> {
    db.query_row(
        "SELECT generation, (SELECT count(*) FROM schedule_receipt),
        (SELECT count(*) FROM schedule_binding),
        (SELECT count(*) FROM schedule_binding b LEFT JOIN schedule_binding_lifecycle l USING(token_digest)
         WHERE b.task_id IS NOT NULL AND coalesce(l.one_shot,0)=0)
         FROM schedule_projection_state WHERE singleton=1",
        [],
        |row| {
            Ok(Capacity {
                generation: row.get(0)?,
                receipt_slots: (MAX_RECEIPTS - row.get::<_, i64>(1)?).max(0),
                binding_slots: (MAX_BINDINGS - row.get::<_, i64>(2)?).max(0),
                legacy_unresolved_bindings: row.get(3)?,
            })
        },
    )
}

pub(super) fn sweep_bindings(db: &Connection, now: &str, keep: &str) -> rusqlite::Result<()> {
    // There is no durable P acknowledgement at this seam. Keep the digests
    // independently of projection retention, with no age-based eviction.
    db.execute("INSERT INTO schedule_receipt_confirmation
        SELECT b.token_digest,r.source_event_id,r.digest,r.task_id,r.phase
          FROM schedule_binding b JOIN schedule_receipt r USING(task_id)
          LEFT JOIN schedule_binding_lifecycle l USING(token_digest)
         WHERE b.token_digest != ?1 AND (
           (r.phase IN ('created','cancelled') AND EXISTS (
             SELECT 1 FROM schedule_receipt c WHERE c.task_id=b.task_id AND c.phase='cancelled'))
           OR (r.phase='created' AND EXISTS (SELECT 1 FROM schedule_receipt_confirmation p
                 WHERE p.token_digest=b.token_digest AND p.phase='occurrence'))
           OR (l.one_shot=1 AND l.occurrence_floor='' AND r.phase IN ('created','occurrence')
             AND (SELECT count(*) FROM schedule_receipt s WHERE s.task_id=b.task_id AND s.phase='occurrence')=1))
        ON CONFLICT(token_digest,source_event_id) DO NOTHING", [keep])?;
    db.execute("DELETE FROM schedule_binding WHERE token_digest != ?2 AND ((task_id IS NULL AND expires_at < ?1)
        OR (EXISTS (SELECT 1 FROM schedule_receipt_confirmation p
                    WHERE p.token_digest=schedule_binding.token_digest AND p.phase='created')
            AND EXISTS (SELECT 1 FROM schedule_receipt_confirmation p
                        WHERE p.token_digest=schedule_binding.token_digest AND p.phase IN ('cancelled','occurrence'))
            AND NOT EXISTS (SELECT 1 FROM schedule_binding_lifecycle l WHERE l.token_digest=schedule_binding.token_digest
                AND l.one_shot=1 AND (l.occurrence_floor!='' OR EXISTS (
                    SELECT 1 FROM schedule_receipt r WHERE r.task_id=schedule_binding.task_id AND r.phase='occurrence'))
                AND NOT EXISTS (SELECT 1 FROM schedule_receipt_confirmation p
                                WHERE p.token_digest=l.token_digest AND p.phase='occurrence'))))",
        params![now,keep])?;
    db.execute("DELETE FROM schedule_memory_binding WHERE token_digest NOT IN (SELECT token_digest FROM schedule_binding)", [])?;
    db.execute("DELETE FROM schedule_binding_lifecycle WHERE token_digest NOT IN (SELECT token_digest FROM schedule_binding)", [])?;
    Ok(())
}

pub(super) fn bump(db: &Connection) -> rusqlite::Result<()> {
    db.execute(
        "UPDATE schedule_projection_state SET generation=generation+1 WHERE singleton=1",
        [],
    )?;
    Ok(())
}

pub(super) fn sweep_receipts(db: &Connection, limit: i64) -> rusqlite::Result<()> {
    // A live occurrence can be removed only as part of a prefix for its task.
    // The floor and deletion are in the same writer transaction.
    // Ambiguous pre-upgrade one-shot rows still support exact retries. Don't
    // reduce them to a floor without a uniquely attributable terminal proof.
    let eligible = "phase='occurrence' AND NOT EXISTS (
        SELECT 1 FROM schedule_binding b JOIN schedule_binding_lifecycle l USING(token_digest)
        WHERE b.task_id=r.task_id AND l.one_shot=1
        AND NOT EXISTS (SELECT 1 FROM schedule_receipt_confirmation p
                       WHERE p.token_digest=b.token_digest AND p.phase='occurrence'))";
    let boundary: Option<String> = db.query_row(
        &format!(
            "SELECT max(planned_at) FROM (
        SELECT planned_at FROM schedule_receipt r WHERE {eligible}
        ORDER BY planned_at,source_event_id LIMIT ?1)"
        ),
        [limit],
        |row| row.get(0),
    )?;
    let changed = if let Some(boundary) = boundary {
        db.execute(&format!("INSERT INTO schedule_binding_lifecycle(token_digest, occurrence_floor)
            SELECT b.token_digest,max(r.planned_at) FROM schedule_receipt r JOIN schedule_binding b USING(task_id)
             WHERE {eligible} AND r.planned_at <= ?1 GROUP BY b.token_digest
            ON CONFLICT(token_digest) DO UPDATE SET occurrence_floor=max(occurrence_floor, excluded.occurrence_floor)"), [&boundary])?;
        db.execute(
            &format!("DELETE FROM schedule_receipt AS r WHERE {eligible} AND planned_at <= ?1"),
            [&boundary],
        )?
    } else {
        return sweep_detached(db, limit);
    };
    if changed > 0 {
        bump(db)?;
    }
    Ok(())
}

fn sweep_detached(db: &Connection, limit: i64) -> rusqlite::Result<()> {
    let mut query = db.prepare(
        "SELECT r.task_id FROM schedule_receipt r LEFT JOIN schedule_binding b USING(task_id)
        WHERE b.task_id IS NULL GROUP BY r.task_id ORDER BY min(r.recorded_at),r.task_id LIMIT ?1",
    )?;
    let tasks = query
        .query_map([limit], |row| row.get::<_, String>(0))?
        .collect::<Result<Vec<_>, _>>()?;
    for task in &tasks {
        db.execute(
            "DELETE FROM schedule_cancel_source WHERE task_id=?1",
            [task],
        )?;
        db.execute("DELETE FROM schedule_receipt WHERE task_id=?1", [task])?;
    }
    if !tasks.is_empty() {
        bump(db)?;
    }
    Ok(())
}

pub(super) fn occurrence_floor(db: &Connection, token: &str) -> rusqlite::Result<String> {
    Ok(db
        .query_row(
            "SELECT occurrence_floor FROM schedule_binding_lifecycle WHERE token_digest=?1",
            [token],
            |r| r.get(0),
        )
        .optional()?
        .unwrap_or_default())
}

pub(super) fn retain_priority(db: &Connection, keep: &str) -> rusqlite::Result<()> {
    if facts(db)?.receipt_slots == 0 {
        let before = facts(db)?;
        sweep_bindings(db, &pet_kernel::time::now_rfc3339_millis(), keep)?;
        if facts(db)?.binding_slots > before.binding_slots {
            bump(db)?;
        }
        sweep_receipts(db, 1)?;
    }
    Ok(())
}

pub(super) fn maintain(db: &Connection, now: &str) -> rusqlite::Result<Capacity> {
    let before = facts(db)?;
    sweep_bindings(db, now, "")?;
    if facts(db)?.binding_slots > before.binding_slots {
        bump(db)?;
    }
    if before.receipt_slots == 0 {
        let target = MAX_BINDINGS / 4;
        sweep_receipts(db, target)?;
        if facts(db)?.receipt_slots < target {
            sweep_detached(db, target)?;
        }
    }
    facts(db)
}

pub(super) fn record_cancel(
    db: &Connection,
    task: &str,
    source: &super::CancelSource,
) -> rusqlite::Result<()> {
    db.execute(
        "INSERT INTO schedule_cancel_source VALUES (?1,?2,?3,?4,?5)",
        params![
            task,
            source.session_id,
            source.branch_id,
            source.turn_id,
            source.operation_id
        ],
    )?;
    Ok(())
}

pub(super) fn has_confirmation(db: &Connection, token: &str) -> rusqlite::Result<bool> {
    db.query_row(
        "SELECT EXISTS(SELECT 1 FROM schedule_receipt_confirmation
        WHERE token_digest=?1)",
        [token],
        |row| row.get(0),
    )
}

pub(super) fn confirmation(
    db: &Connection,
    token: &str,
    task: &str,
    event: &str,
) -> rusqlite::Result<Option<String>> {
    // The caller already recomputed K, which commits to scope, task and phase.
    db.query_row(
        "SELECT digest FROM schedule_receipt_confirmation
        WHERE token_digest=?1 AND task_id=?2 AND source_event_id=?3",
        params![token, task, event],
        |row| row.get(0),
    )
    .optional()
}

pub(super) fn task_claimed(db: &Connection, task: &str) -> rusqlite::Result<bool> {
    db.query_row("SELECT EXISTS(SELECT 1 FROM schedule_binding WHERE task_id=?1)
        OR EXISTS(SELECT 1 FROM schedule_receipt_confirmation WHERE task_id=?1 AND phase='created')", [task], |row| row.get(0))
}

pub(super) fn confirm_one_shot(
    db: &Connection,
    token: &str,
    task: &str,
    event: &str,
    digest: &str,
) -> rusqlite::Result<()> {
    db.execute(
        "INSERT INTO schedule_receipt_confirmation VALUES (?1,?2,?3,?4,'occurrence')",
        params![token, event, digest, task],
    )?;
    Ok(())
}

pub(super) fn is_one_shot(db: &Connection, token: &str) -> rusqlite::Result<bool> {
    db.query_row("SELECT EXISTS(SELECT 1 FROM schedule_binding_lifecycle WHERE token_digest=?1 AND one_shot=1)
        OR EXISTS(SELECT 1 FROM schedule_memory_binding WHERE token_digest=?1)", [token], |row| row.get(0))
}

pub(super) fn one_shot_settled(db: &Connection, token: &str, task: &str) -> rusqlite::Result<bool> {
    db.query_row("SELECT EXISTS(SELECT 1 FROM schedule_receipt_confirmation WHERE token_digest=?1 AND phase='occurrence')
        OR EXISTS(SELECT 1 FROM schedule_receipt WHERE task_id=?2 AND phase='occurrence')
        OR EXISTS(SELECT 1 FROM schedule_binding_lifecycle WHERE token_digest=?1 AND occurrence_floor!='')",
        params![token,task], |row| row.get(0))
}
