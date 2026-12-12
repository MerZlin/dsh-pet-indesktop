use pet_kernel::canonical::sha256_digest;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::Value;
use std::io::Read;

use super::digest;
use crate::blob::BlobStore;

pub(super) const SCHEMA: &str = "CREATE TABLE IF NOT EXISTS schedule_legacy_scan (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), cursor TEXT NOT NULL
); INSERT OR IGNORE INTO schedule_legacy_scan VALUES (1, '');";

pub(super) fn reconcile(db: &Connection, blobs: &BlobStore) -> rusqlite::Result<()> {
    let cursor: String = db.query_row("SELECT cursor FROM schedule_legacy_scan", [], |row| {
        row.get(0)
    })?;
    let mut query = db.prepare("SELECT b.token_digest,b.task_id FROM schedule_binding b
        LEFT JOIN schedule_binding_lifecycle l USING(token_digest)
        WHERE b.token_digest>?1 AND b.task_id IS NOT NULL AND coalesce(l.one_shot,0)=0
        AND NOT EXISTS (SELECT 1 FROM schedule_receipt r WHERE r.task_id=b.task_id AND r.phase='cancelled')
        AND (SELECT count(*) FROM schedule_receipt r WHERE r.task_id=b.task_id AND r.phase='occurrence')=1
        ORDER BY b.token_digest LIMIT 64")?;
    let rows = query
        .query_map([cursor], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    for (token, task) in &rows {
        // Join the original binding back to its own call, never to a caller's
        // claim about the definition or to an arbitrary occurrence on the task.
        let evidence: Option<(String, String)> = db.query_row("SELECT
            json_extract(e.envelope,'$.payload.argumentsRef.digest'),
            json_extract(e.envelope,'$.payload.argumentsDigest')
          FROM schedule_binding b JOIN events e ON e.session_id=b.session_id AND e.branch_id=b.branch_id
             AND e.turn_id=b.turn_id AND e.operation_id=b.operation_id
          JOIN schedule_receipt s ON s.task_id=b.task_id AND s.phase='occurrence'
          JOIN schedule_receipt c ON c.task_id=b.task_id AND c.phase='created'
          WHERE b.token_digest=?1 AND s.planned_at=c.planned_at AND e.category='tool_call'
             AND json_extract(e.envelope,'$.identity.profileId')=b.profile_id
             AND json_extract(e.envelope,'$.identity.backendId')=b.backend_id
             AND json_extract(e.envelope,'$.payload.toolName')='schedule.create'
             AND json_type(e.envelope,'$.payload.argumentsRef.digest')='text'
             AND json_type(e.envelope,'$.payload.argumentsDigest')='text' LIMIT 1", [token],
            |r| Ok((r.get(0)?, r.get(1)?))).optional()?;
        if evidence.is_some_and(|(blob, arguments)| one_shot(blobs, &blob, &arguments)) {
            // Confirm the exact durable receipt, even if an earlier sweep moved
            // the floor. Never synthesize a receipt or move the floor backwards.
            db.execute(
                "INSERT INTO schedule_receipt_confirmation
                SELECT ?1,source_event_id,digest,task_id,phase FROM schedule_receipt
                 WHERE task_id=?2 AND phase='occurrence'
                ON CONFLICT(token_digest,source_event_id) DO NOTHING",
                params![token, task],
            )?;
            db.execute(
                "INSERT INTO schedule_binding_lifecycle(token_digest,one_shot) VALUES (?1,1)
                ON CONFLICT(token_digest) DO UPDATE SET one_shot=1",
                [token],
            )?;
        }
    }
    let next = if rows.len() == 64 {
        rows.last()
            .map(|(token, _)| token.as_str())
            .unwrap_or_default()
    } else {
        ""
    };
    db.execute(
        "UPDATE schedule_legacy_scan SET cursor=?1 WHERE cursor!=?1",
        [next],
    )?;
    Ok(())
}

fn one_shot(blobs: &BlobStore, blob: &str, arguments: &str) -> bool {
    let Ok(path) = blobs.path_for(blob) else {
        return false;
    };
    let Ok(file) = std::fs::File::open(path) else {
        return false;
    };
    let mut bytes = Vec::new();
    if file.take(4097).read_to_end(&mut bytes).is_err()
        || bytes.len() > 4096
        || sha256_digest(&bytes) != blob
    {
        return false;
    }
    let Ok(value) = serde_json::from_slice::<Value>(&bytes) else {
        return false;
    };
    value
        .get("when")
        .is_some_and(|when| when.is_i64() || when.is_string())
        && value.get("every").is_none()
        && digest(&value).is_ok_and(|hash| hash == arguments)
}
