use pet_kernel::time::format_rfc3339_millis;
use rusqlite::{params, Connection};
use serde_json::json;

use super::{digest, hex, Receipt};
use crate::{classify_sqlite, StoreError};

pub(super) const SCHEMA: &str = "CREATE TABLE IF NOT EXISTS schedule_cancel_dispatch (
    delivery_digest TEXT PRIMARY KEY, profile_id TEXT NOT NULL, backend_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL, session_id TEXT NOT NULL, branch_id TEXT NOT NULL,
    turn_id TEXT NOT NULL, operation_id TEXT NOT NULL, task_id TEXT NOT NULL,
    arguments_digest TEXT NOT NULL, recover_until TEXT NOT NULL
); CREATE INDEX IF NOT EXISTS schedule_cancel_dispatch_expiry ON schedule_cancel_dispatch(recover_until);";

const MAX_PENDING: i64 = 16_384;
const RECOVERY_MS: u128 = 90 * 24 * 60 * 60 * 1000;

pub(crate) fn record(
    db: &mut Connection,
    identity: &pet_kernel::Identity,
    workspace: &str,
    task: &str,
    delivery: &str,
) -> Result<bool, StoreError> {
    let (Some(turn), Some(operation)) = (&identity.turn_id, &identity.operation_id) else {
        return Ok(false);
    };
    if !hex(task, 32) || !hex(delivery, 64) {
        return Ok(false);
    }
    let delivery = digest(&json!(delivery))?;
    let arguments = digest(&json!({"taskId":task}))?;
    let now = pet_kernel::time::now_epoch_millis();
    let tx = db.transaction().map_err(|e| classify_sqlite(&e))?;
    let stored = (|| -> rusqlite::Result<bool> {
        tx.execute(
            "DELETE FROM schedule_cancel_dispatch WHERE recover_until < ?1",
            [format_rfc3339_millis(now)],
        )?;
        let used: i64 = tx.query_row("SELECT count(*) FROM schedule_cancel_dispatch", [], |r| {
            r.get(0)
        })?;
        if used >= MAX_PENDING {
            return Ok(false);
        }
        tx.execute(
            "INSERT INTO schedule_cancel_dispatch VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11)",
            params![
                delivery,
                identity.profile_id,
                identity.backend_id,
                workspace,
                identity.session_id,
                identity.branch_id,
                turn,
                operation,
                task,
                arguments,
                format_rfc3339_millis(now + RECOVERY_MS)
            ],
        )?;
        Ok(true)
    })()
    .map_err(|e| classify_sqlite(&e))?;
    tx.commit().map_err(|e| classify_sqlite(&e))?;
    Ok(stored)
}

pub(crate) fn discard(db: &Connection, proof: &str) -> Result<(), StoreError> {
    let proof = digest(&json!(proof))?;
    db.execute(
        "DELETE FROM schedule_cancel_dispatch WHERE delivery_digest=?1",
        [proof],
    )
    .map_err(|e| classify_sqlite(&e))?;
    Ok(())
}

pub(super) fn consume(
    db: &Connection,
    receipt: &Receipt,
    delivery: &str,
) -> rusqlite::Result<bool> {
    let Some(source) = &receipt.cancel_source else {
        return Ok(false);
    };
    let owner = &receipt.origin;
    let arguments = digest(&json!({"taskId":receipt.task_id})).expect("valid task id");
    let deleted = db.execute(
        "DELETE FROM schedule_cancel_dispatch
        WHERE delivery_digest=?1 AND profile_id=?2 AND backend_id=?3 AND workspace_id=?4
          AND session_id=?5 AND branch_id=?6 AND turn_id=?7 AND operation_id=?8
          AND task_id=?9 AND arguments_digest=?10 AND recover_until>=?11",
        params![
            delivery,
            owner.profile_id,
            owner.backend_id,
            owner.workspace_id,
            source.session_id,
            source.branch_id,
            source.turn_id,
            source.operation_id,
            receipt.task_id,
            arguments,
            pet_kernel::time::now_rfc3339_millis()
        ],
    )?;
    Ok(deleted == 1)
}
