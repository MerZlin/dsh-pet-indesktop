use pet_kernel::canonical::{payload_digest, sha256_digest};
use pet_kernel::ids::is_namespaced_id;
use pet_kernel::time::{now_rfc3339_millis, parse_rfc3339_millis};
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::{classify_sqlite, StoreError};

pub(crate) mod cancel_dispatch;
mod capacity;
mod legacy;
pub use capacity::Capacity;

const MAX_RECEIPTS: i64 = 16_384;
const MAX_BINDINGS: i64 = 4096;
const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS schedule_binding (
    token_digest TEXT PRIMARY KEY, profile_id TEXT NOT NULL, backend_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL, session_id TEXT NOT NULL, branch_id TEXT NOT NULL,
    turn_id TEXT NOT NULL, operation_id TEXT NOT NULL, task_id TEXT UNIQUE, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schedule_memory_binding (
    token_digest TEXT PRIMARY KEY, confirmed_digest TEXT NOT NULL, workspace_digest TEXT NOT NULL,
    mutation_id TEXT
);
CREATE TABLE IF NOT EXISTS schedule_receipt (
    source_event_id TEXT PRIMARY KEY, digest TEXT NOT NULL, task_id TEXT NOT NULL,
    occurrence_key TEXT NOT NULL, phase TEXT NOT NULL, profile_id TEXT NOT NULL,
    backend_id TEXT NOT NULL, product_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
    session_id TEXT NOT NULL, branch_id TEXT NOT NULL, turn_id TEXT NOT NULL, operation_id TEXT NOT NULL,
    planned_at TEXT NOT NULL, recorded_at TEXT NOT NULL, status TEXT NOT NULL, code TEXT NOT NULL,
    UNIQUE(task_id, occurrence_key, phase)
);
CREATE INDEX IF NOT EXISTS schedule_receipt_scope
    ON schedule_receipt(profile_id, backend_id, workspace_id, session_id, branch_id, recorded_at DESC, source_event_id DESC);
"#;

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Origin {
    pub profile_id: String,
    pub backend_id: String,
    pub workspace_id: String,
    pub session_id: String,
    pub branch_id: String,
    pub turn_id: String,
    pub operation_id: String,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Receipt {
    source_event_id: String,
    task_id: String,
    occurrence_key: String,
    phase: String,
    origin: Origin,
    product_id: String,
    planned_at: String,
    recorded_at: String,
    status: String,
    code: String,
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "present"
    )]
    schema_version: Option<u32>,
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "present"
    )]
    cancel_source: Option<CancelSource>,
}

fn present<'de, D: serde::Deserializer<'de>, T: Deserialize<'de>>(
    d: D,
) -> Result<Option<T>, D::Error> {
    T::deserialize(d).map(Some)
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct CancelSource {
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "present"
    )]
    delivery_proof: Option<String>,
    session_id: String,
    branch_id: String,
    turn_id: String,
    operation_id: String,
}

impl CancelSource {
    fn valid(&self) -> bool {
        [
            &self.session_id,
            &self.branch_id,
            &self.turn_id,
            &self.operation_id,
        ]
        .iter()
        .all(|id| is_namespaced_id(id))
    }
}

fn digest(value: &Value) -> Result<String, StoreError> {
    payload_digest(value)
        .map_err(|_| StoreError::IllegalState("cannot digest schedule receipt".into()))
}

pub(crate) fn ensure_schema(connection: &Connection) -> Result<(), StoreError> {
    connection
        .execute_batch(SCHEMA)
        .and_then(|()| connection.execute_batch(capacity::SCHEMA))
        .and_then(|()| connection.execute_batch(legacy::SCHEMA))
        .and_then(|()| connection.execute_batch(cancel_dispatch::SCHEMA))
        .map_err(|e| classify_sqlite(&e))
}

pub(crate) fn maintain(
    connection: &mut Connection,
    blobs: &crate::blob::BlobStore,
) -> Result<Capacity, StoreError> {
    let tx = connection.transaction().map_err(|e| classify_sqlite(&e))?;
    legacy::reconcile(&tx, blobs).map_err(|e| classify_sqlite(&e))?;
    let facts = capacity::maintain(&tx, &now_rfc3339_millis()).map_err(|e| classify_sqlite(&e))?;
    tx.commit().map_err(|e| classify_sqlite(&e))?;
    Ok(facts)
}

pub(crate) fn revoke_removed_domains(
    connection: &Connection,
    before: Option<&Value>,
    after: &Value,
) -> Result<(), StoreError> {
    let Some(old) = before.and_then(|value| value["workspaces"].as_array()) else {
        return Ok(());
    };
    let new = after["workspaces"]
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or_default();
    for row in old {
        let Some(workspace) = row["workspaceId"].as_str() else {
            continue;
        };
        if !new.iter().any(|entry| entry["workspaceId"] == workspace) {
            connection
                .execute(
                    "DELETE FROM schedule_memory_binding WHERE token_digest IN
                (SELECT token_digest FROM schedule_binding WHERE workspace_id=?1)",
                    [workspace],
                )
                .map_err(|error| classify_sqlite(&error))?;
        }
    }
    Ok(())
}

fn workspace_digest(
    connection: &Connection,
    workspace: &str,
) -> Result<Option<String>, StoreError> {
    let document = crate::config::read_document(connection, "harness.execution")?;
    let Some(row) = document
        .as_ref()
        .and_then(|record| record.document["workspaces"].as_array())
        .and_then(|rows| rows.iter().find(|row| row["workspaceId"] == workspace))
    else {
        return Ok(None);
    };
    let Some(path) = row["canonicalPath"].as_str() else {
        return Ok(None);
    };
    if !std::path::Path::new(path).is_dir() {
        return Ok(None);
    }
    Ok(Some(digest(row)?))
}

pub(crate) fn bind(
    connection: &mut Connection,
    token: &str,
    origin: Origin,
    expires: &str,
    text: Option<String>,
    one_shot: bool,
) -> Result<bool, StoreError> {
    let tx = connection.transaction().map_err(|e| classify_sqlite(&e))?;
    let memory = match text {
        Some(text) => workspace_digest(&tx, &origin.workspace_id)?.map(|domain| (text, domain)),
        None => None,
    };
    let inserted = (|| -> rusqlite::Result<bool> {
        let token = digest(&json!(token)).expect("a string is digestible");
        if capacity::has_confirmation(&tx, &token)? {
            return Ok(false);
        }
        let now = now_rfc3339_millis();
        let used: i64 = tx.query_row("SELECT count(*) FROM schedule_binding", [], |row| {
            row.get(0)
        })?;
        if used >= MAX_BINDINGS {
            capacity::sweep_bindings(&tx, &now, "")?;
            let remaining: i64 =
                tx.query_row("SELECT count(*) FROM schedule_binding", [], |row| {
                    row.get(0)
                })?;
            if remaining >= MAX_BINDINGS {
                return Ok(false);
            }
            capacity::bump(&tx)?;
        }
        tx.execute(
            "INSERT INTO schedule_binding VALUES (?1,?2,?3,?4,?5,?6,?7,?8,NULL,?9)",
            params![
                token,
                origin.profile_id,
                origin.backend_id,
                origin.workspace_id,
                origin.session_id,
                origin.branch_id,
                origin.turn_id,
                origin.operation_id,
                expires
            ],
        )?;
        if one_shot || memory.is_some() {
            tx.execute(
                "INSERT INTO schedule_binding_lifecycle(token_digest,one_shot) VALUES (?1,1)",
                [&token],
            )?;
        }
        if let Some((text, workspace)) = memory {
            let text = digest(&json!(text)).expect("a string is digestible");
            tx.execute(
                "INSERT INTO schedule_memory_binding VALUES (?1,?2,?3,NULL)",
                params![token, text, workspace],
            )?;
        }
        Ok(true)
    })()
    .map_err(|e| classify_sqlite(&e))?;
    tx.commit().map_err(|e| classify_sqlite(&e))?;
    Ok(inserted)
}

fn hex(text: &str, size: usize) -> bool {
    text.len() == size
        && text
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

/// One scheduled write asking the store whether its binding still permits it: the token
/// and task the schedule was bound under, the memory row it would write, and the
/// mutation that carries it.
pub(crate) struct MemoryPermit<'a> {
    pub token: &'a str,
    pub task: &'a str,
    pub workspace: &'a str,
    pub profile: &'a str,
    pub source: &'a crate::memory::SourceRef,
    pub text: &'a str,
    pub mutation_id: &'a str,
}

pub(crate) fn permits_memory(
    connection: &Connection,
    permit: &MemoryPermit<'_>,
) -> Result<bool, StoreError> {
    let MemoryPermit {
        token,
        task,
        workspace,
        profile,
        source,
        text,
        mutation_id,
    } = *permit;
    if !hex(token, 64) || !hex(task, 32) {
        return Ok(false);
    }
    let token = digest(&json!(token))?;
    let Some(domain) = workspace_digest(connection, workspace)? else {
        return Ok(false);
    };
    let text = digest(&json!(text))?;
    let allowed = connection.query_row(
        "SELECT EXISTS(SELECT 1 FROM schedule_binding b JOIN schedule_memory_binding m USING(token_digest)
            WHERE b.token_digest=?1 AND b.task_id=?2 AND m.workspace_digest=?8 AND m.confirmed_digest=?9
            AND b.workspace_id=?3 AND b.profile_id=?4 AND b.session_id=?5 AND b.turn_id=?6 AND b.operation_id=?7
            AND (m.mutation_id IS NULL OR m.mutation_id=?10)
            AND NOT EXISTS(SELECT 1 FROM schedule_receipt r WHERE r.task_id=b.task_id AND r.phase='cancelled'))",
        params![token,task,workspace,profile,source.session_id,source.turn_id,source.event_id,domain,text,mutation_id],
        |row| row.get::<_, bool>(0),
    ).map_err(|e| classify_sqlite(&e))?;
    if allowed {
        connection.execute("UPDATE schedule_memory_binding SET mutation_id=?1 WHERE token_digest=?2 AND mutation_id IS NULL",
            params![mutation_id, token]).map_err(|e| classify_sqlite(&e))?;
    }
    Ok(allowed)
}

fn replay_outcome(prior: &str, content_hash: &str) -> &'static str {
    if prior == content_hash {
        "replayed"
    } else {
        "conflict"
    }
}

pub(crate) fn publish(
    connection: &mut Connection,
    token: &str,
    receipt: Receipt,
) -> Result<&'static str, StoreError> {
    let r = receipt;
    if !hex(token, 64)
        || !hex(&r.task_id, 32)
        || !hex(&r.source_event_id, 64)
        || r.code.len() > 64
        || !r
            .code
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
        || r.product_id.len() > 256
        || !r.product_id.starts_with("product:")
        || parse_rfc3339_millis(&r.recorded_at).is_none()
        || parse_rfc3339_millis(&r.planned_at).is_none()
        || !match r.phase.as_str() {
            "created" => r.occurrence_key.is_empty() && r.status == "created",
            "cancelled" => r.occurrence_key.is_empty() && r.status == "cancelled",
            "occurrence" => {
                hex(&r.occurrence_key, 16)
                    && matches!(
                        r.status.as_str(),
                        "executed"
                            | "delivered"
                            | "deferred"
                            | "failed"
                            | "skipped"
                            | "missed"
                            | "outcome_unknown"
                            | "cancelled"
                    )
            }
            _ => false,
        }
    {
        return Ok("invalid");
    }
    // A receipt either carries no cancellation columns at all (the v1 shape) or a
    // complete, valid v2 cancellation; anything in between is invalid.
    let carries_no_cancellation = r.schema_version.is_none() && r.cancel_source.is_none();
    let carries_valid_cancellation = r.schema_version == Some(2)
        && r.phase == "cancelled"
        && r.cancel_source.as_ref().is_some_and(CancelSource::valid);
    if !(carries_no_cancellation || carries_valid_cancellation) {
        return Ok("invalid");
    }
    // Identity stays stable across versions. Attribution is content, so changing
    // the canceller on an existing cancellation is a digest conflict.
    let event = digest(&json!([
        "schedule-receipt-v1",
        r.origin,
        r.product_id,
        r.task_id,
        r.phase,
        r.occurrence_key
    ]))?;
    if event.strip_prefix("sha256:") != Some(r.source_event_id.as_str()) {
        return Ok("invalid");
    }
    let token_hash = digest(&json!(token))?;
    let content = serde_json::to_value(&r)
        .map_err(|_| StoreError::IllegalState("invalid schedule receipt".into()))?;
    let content_hash = digest(&content)?;
    let tx = connection.transaction().map_err(|e| classify_sqlite(&e))?;
    let o = &r.origin;
    let outcome = (|| -> rusqlite::Result<&'static str> {
        let binding = tx.query_row("SELECT task_id FROM schedule_binding WHERE token_digest=?1 AND profile_id=?2
            AND backend_id=?3 AND workspace_id=?4 AND session_id=?5 AND branch_id=?6 AND turn_id=?7 AND operation_id=?8",
            params![token_hash,o.profile_id,o.backend_id,o.workspace_id,o.session_id,o.branch_id,o.turn_id,o.operation_id],
            |row| row.get::<_, Option<String>>(0)).optional()?;
        let proof = || capacity::confirmation(&tx, &token_hash, &r.task_id, &r.source_event_id);
        let Some(task) = binding else {
            return Ok(proof()?.map_or("refused", |prior| replay_outcome(&prior, &content_hash)));
        };
        if task.as_ref().is_some_and(|id| id != &r.task_id) || (task.is_none() && r.phase != "created") {
            return Ok("refused");
        }
        if task.is_none() && capacity::task_claimed(&tx, &r.task_id)? {
            return Ok("conflict");
        }
        if let Some(prior) = proof()? {
            return Ok(replay_outcome(&prior, &content_hash));
        }
        if let Some(prior) = tx.query_row("SELECT digest FROM schedule_receipt WHERE source_event_id=?1", [&r.source_event_id],
                |row| row.get::<_, String>(0)).optional()? {
            return Ok(if task.is_some() { replay_outcome(&prior, &content_hash) } else { "conflict" });
        }
        if task.is_some() {
            let (product, created): (String, String) = tx.query_row("SELECT product_id, recorded_at FROM schedule_receipt WHERE task_id=?1 AND occurrence_key='' AND phase='created'",
                [&r.task_id], |row| Ok((row.get(0)?, row.get(1)?)))?;
            if product != r.product_id { return Ok("refused"); }
            if r.phase == "created" || r.recorded_at < created { return Ok("conflict"); }
            if r.phase == "occurrence" {
                let cancelled: Option<String> = tx.query_row("SELECT recorded_at FROM schedule_receipt WHERE task_id=?1 AND occurrence_key='' AND phase='cancelled'",
                    [&r.task_id], |row| row.get(0)).optional()?;
                if cancelled.is_some_and(|at| r.planned_at >= at) { return Ok("conflict"); }
            }
        }
        let one_shot = capacity::is_one_shot(&tx, &token_hash)?;
        if r.phase == "occurrence" {
            let expected = sha256_digest(format!("{}|{}Z", r.task_id, &r.planned_at[..19]).as_bytes());
            if r.planned_at[19..] != *".000Z" || r.occurrence_key != expected[7..23] {
                return Ok("invalid");
            }
            if r.planned_at <= capacity::occurrence_floor(&tx, &token_hash)? {
                return Ok("retired");
            }
        }
        if let Some(source) = &r.cancel_source {
            let Some(delivery) = &source.delivery_proof else { return Ok("cancel_proof_missing"); };
            if !hex(delivery, 64) { return Ok("refused"); }
            let hash = digest(&json!(delivery)).expect("valid delivery proof");
            if !cancel_dispatch::consume(&tx, &r, &hash)? { return Ok("refused"); }
        }
        if one_shot && r.phase == "occurrence" && capacity::one_shot_settled(&tx, &token_hash, &r.task_id)? {
            return Ok("conflict");
        }
        if r.phase != "occurrence" || one_shot {
            capacity::retain_priority(&tx, &token_hash)?;
        }
        let used: i64 = tx.query_row("SELECT count(*) FROM schedule_receipt", [], |row| row.get(0))?;
        if used >= MAX_RECEIPTS { return Ok("receipt_limit"); }
        if r.phase == "occurrence" && r.planned_at <= capacity::occurrence_floor(&tx, &token_hash)? {
            // A floor raised by this attempt will roll back with the rejected
            // write. Only an already durable floor warrants 'retired'.
            return Ok("conflict");
        }
        let inserted = tx.execute("INSERT OR IGNORE INTO schedule_receipt VALUES
            (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17)",
            params![r.source_event_id,content_hash,r.task_id,r.occurrence_key,r.phase,o.profile_id,o.backend_id,r.product_id,
                    o.workspace_id,o.session_id,o.branch_id,o.turn_id,o.operation_id,r.planned_at,r.recorded_at,r.status,r.code])?;
        if inserted == 0 { return Ok("conflict"); }
        if one_shot && r.phase == "occurrence" {
            capacity::confirm_one_shot(&tx, &token_hash, &r.task_id, &r.source_event_id, &content_hash)?;
        }
        if let Some(source) = &r.cancel_source {
            capacity::record_cancel(&tx, &r.task_id, source)?;
        }
        if task.is_none() {
            tx.execute("UPDATE schedule_binding SET task_id=?1 WHERE token_digest=?2", params![r.task_id,token_hash])?;
        }
        Ok("accepted")
    })().map_err(|e| classify_sqlite(&e))?;
    if outcome == "accepted" {
        tx.commit().map_err(|e| classify_sqlite(&e))?;
    } else {
        tx.rollback().map_err(|e| classify_sqlite(&e))?;
    }
    Ok(outcome)
}
