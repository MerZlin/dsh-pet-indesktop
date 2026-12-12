//! Configuration documents: the versioned, compare-and-swap store of the
//! settings that drive execution.
//!
//! This is a *different fact domain* from the run history, and it is stored
//! separately for that reason (see `HARNESS-V2-CAPABILITY-PLAN` A1): a settings
//! save is not a user turn, so it must not be written as one. What it does share
//! with the event log is the only thing that matters for correctness — the single
//! writer thread, one transaction per mutation, and the lease that makes "one
//! writer per profile" structural.
//!
//! Two properties are the whole point of this table:
//!
//! * **CAS.** A save names the revision it read. If somebody else moved the
//!   document first, the save loses and is told the winning document, so the
//!   panel can show the user the diff instead of overwriting work it never saw.
//! * **Idempotent mutation ledger.** A save carries a `mutationId`. If the reply
//!   is lost, the retry finds the recorded outcome and returns *that* — the
//!   original revision and document — instead of applying the patch twice. A
//!   retry that reuses the id with different content is refused: that is a bug in
//!   the caller, not a save to guess about.
//!
//! Additive, like the import and retention tables: an older build that never
//! reads these tables ignores them, and no existing row or column changes
//! meaning, so `format_version` does not move.

use rusqlite::{Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use pet_kernel::canonical::payload_digest;
use pet_kernel::time::now_rfc3339_millis;

use crate::error::{classify_sqlite, StoreError};

pub const SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS config_documents (
    namespace        TEXT PRIMARY KEY,
    revision         INTEGER NOT NULL,
    document         TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    last_mutation_id TEXT
);

CREATE TABLE IF NOT EXISTS config_mutations (
    mutation_id       TEXT PRIMARY KEY,
    namespace         TEXT NOT NULL,
    expected_revision INTEGER,
    request_digest    TEXT NOT NULL,
    applied_revision  INTEGER NOT NULL,
    activation        TEXT NOT NULL,
    document          TEXT NOT NULL,
    recorded_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS config_mutations_namespace
    ON config_mutations (namespace, recorded_at);
"#;

/// When a committed document takes effect.
///
/// The service decides this and records it, so a panel never has to guess and
/// never shows a draft as if it were live.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Activation {
    /// Nothing running depends on it; the next read already sees it.
    Applied,
    /// A turn is running on the previous snapshot; this one starts with the next.
    NextTurn,
    /// The process read it at startup; only a restart changes behaviour.
    RestartRequired,
}

impl Activation {
    pub fn as_str(self) -> &'static str {
        match self {
            Activation::Applied => "applied",
            Activation::NextTurn => "next_turn",
            Activation::RestartRequired => "restart_required",
        }
    }

    pub fn parse(text: &str) -> Option<Activation> {
        match text {
            "applied" => Some(Activation::Applied),
            "next_turn" => Some(Activation::NextTurn),
            "restart_required" => Some(Activation::RestartRequired),
            _ => None,
        }
    }
}

/// One committed namespace: what it says now, and which revision that is.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfigDocumentRow {
    pub namespace: String,
    pub revision: u64,
    pub document: Value,
    pub updated_at: String,
    pub last_mutation_id: Option<String>,
}

/// One save, as the caller asked for it.
#[derive(Clone, Debug, PartialEq)]
pub struct ConfigPatchRequest {
    pub namespace: String,
    /// The revision the caller read. `None` means "create this namespace"; a
    /// namespace that already exists answers `Conflict` rather than overwriting.
    pub expected_revision: Option<u64>,
    /// What this save will commit.
    pub document: Value,
    /// The identity of the *request*, not of its result.
    ///
    /// A retry must be recognisable even when the document it computed would differ
    /// — the client's request is what it repeats, so that is what is compared. The
    /// same `mutationId` with a different fingerprint is a caller bug, not a save.
    pub fingerprint: Value,
    pub mutation_id: String,
    pub activation: Activation,
}

/// The ledger row a retry is answered from.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfigMutationRow {
    pub mutation_id: String,
    pub namespace: String,
    pub expected_revision: Option<u64>,
    pub request_digest: String,
    pub applied_revision: u64,
    pub activation: Activation,
    pub recorded_at: String,
}

/// What one save produced.
#[derive(Clone, Debug, PartialEq)]
pub enum ConfigPatchOutcome {
    /// This call committed the document.
    Applied(ConfigDocumentRow),
    /// This call is a replay of one that already committed; `document` is the
    /// namespace as it stands *now*, which may be newer than the replayed save.
    Replayed {
        record: ConfigMutationRow,
        document: ConfigDocumentRow,
    },
    /// Somebody else committed first. The caller keeps its draft and shows the
    /// difference; nothing was written.
    Conflict {
        current_revision: u64,
        current_document: Value,
    },
}

pub fn ensure_schema(connection: &Connection) -> Result<(), StoreError> {
    connection
        .execute_batch(SCHEMA_SQL)
        .map_err(|error| classify_sqlite(&error))
}

fn parse_document(namespace: &str, revision: i64, text: &str) -> Result<Value, StoreError> {
    serde_json::from_str(text).map_err(|error| {
        StoreError::IllegalState(format!(
            "config document {namespace} (revision {revision}) is not valid JSON: {error}"
        ))
    })
}

pub fn read_document(
    connection: &Connection,
    namespace: &str,
) -> Result<Option<ConfigDocumentRow>, StoreError> {
    let row = connection
        .query_row(
            "SELECT namespace, revision, document, updated_at, last_mutation_id \
             FROM config_documents WHERE namespace = ?1",
            [namespace],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, Option<String>>(4)?,
                ))
            },
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    let Some((namespace, revision, text, updated_at, last_mutation_id)) = row else {
        return Ok(None);
    };
    let document = parse_document(&namespace, revision, &text)?;
    Ok(Some(ConfigDocumentRow {
        namespace,
        revision: revision as u64,
        document,
        updated_at,
        last_mutation_id,
    }))
}

pub fn read_mutation(
    connection: &Connection,
    mutation_id: &str,
) -> Result<Option<ConfigMutationRow>, StoreError> {
    let row = connection
        .query_row(
            "SELECT mutation_id, namespace, expected_revision, request_digest, \
             applied_revision, activation, recorded_at \
             FROM config_mutations WHERE mutation_id = ?1",
            [mutation_id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, Option<i64>>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, i64>(4)?,
                    row.get::<_, String>(5)?,
                    row.get::<_, String>(6)?,
                ))
            },
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    let Some((
        mutation_id,
        namespace,
        expected_revision,
        request_digest,
        applied_revision,
        activation,
        recorded_at,
    )) = row
    else {
        return Ok(None);
    };
    let activation = Activation::parse(&activation).ok_or_else(|| {
        StoreError::IllegalState(format!(
            "config mutation {mutation_id} records an unknown activation {activation}"
        ))
    })?;
    Ok(Some(ConfigMutationRow {
        mutation_id,
        namespace,
        expected_revision: expected_revision.map(|value| value as u64),
        request_digest,
        applied_revision: applied_revision as u64,
        activation,
        recorded_at,
    }))
}

/// The identity of a save's *content*, so a retry with the same id and the same
/// request is a replay and a retry with a different one is a caller bug.
fn request_digest(request: &ConfigPatchRequest) -> Result<String, StoreError> {
    payload_digest(&request.fingerprint)
        .map_err(|error| StoreError::IllegalState(format!("cannot digest request: {error}")))
}

/// One save, in one transaction.
///
/// Order matters: the ledger is consulted *before* the CAS, so a retry can never
/// be mistaken for a fresh save that happens to conflict.
pub fn apply(
    connection: &mut Connection,
    request: ConfigPatchRequest,
) -> Result<ConfigPatchOutcome, StoreError> {
    let digest = request_digest(&request)?;
    let transaction = connection
        .transaction()
        .map_err(|error| classify_sqlite(&error))?;

    if let Some(record) = read_mutation(&transaction, &request.mutation_id)? {
        if record.request_digest != digest {
            return Err(StoreError::IllegalState(format!(
                "mutation {} was already committed with a different request; a retry must send \
                 the same document and expected revision",
                request.mutation_id
            )));
        }
        let document = read_document(&transaction, &request.namespace)?.ok_or_else(|| {
            StoreError::IllegalState(format!(
                "mutation {} is recorded but namespace {} is missing",
                request.mutation_id, request.namespace
            ))
        })?;
        return Ok(ConfigPatchOutcome::Replayed { record, document });
    }

    let current = read_document(&transaction, &request.namespace)?;
    let current_revision = current.as_ref().map(|row| row.revision).unwrap_or(0);
    let expected = request.expected_revision.unwrap_or(0);
    if expected != current_revision {
        let (revision, document) = match current {
            Some(row) => (row.revision, row.document),
            None => (0, Value::Null),
        };
        return Ok(ConfigPatchOutcome::Conflict {
            current_revision: revision,
            current_document: document,
        });
    }

    let revision = current_revision + 1;
    let now = now_rfc3339_millis();
    let text = serde_json::to_string(&request.document).map_err(|error| {
        StoreError::IllegalState(format!("cannot encode config document: {error}"))
    })?;
    transaction
        .execute(
            "INSERT INTO config_documents (namespace, revision, document, updated_at, \
             last_mutation_id) VALUES (?1, ?2, ?3, ?4, ?5) \
             ON CONFLICT(namespace) DO UPDATE SET revision = ?2, document = ?3, \
             updated_at = ?4, last_mutation_id = ?5",
            rusqlite::params![
                request.namespace,
                revision as i64,
                text,
                now,
                request.mutation_id
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    transaction
        .execute(
            "INSERT INTO config_mutations (mutation_id, namespace, expected_revision, \
             request_digest, applied_revision, activation, document, recorded_at) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            rusqlite::params![
                request.mutation_id,
                request.namespace,
                request.expected_revision.map(|value| value as i64),
                digest,
                revision as i64,
                request.activation.as_str(),
                text,
                now
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    if request.namespace == "harness.execution" {
        crate::schedule_receipt::revoke_removed_domains(
            &transaction,
            current.as_ref().map(|row| &row.document),
            &request.document,
        )?;
    }
    transaction
        .commit()
        .map_err(|error| classify_sqlite(&error))?;

    Ok(ConfigPatchOutcome::Applied(ConfigDocumentRow {
        namespace: request.namespace,
        revision,
        document: request.document,
        updated_at: now,
        last_mutation_id: Some(request.mutation_id),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn activation_round_trips_through_the_recorded_string() {
        for activation in [
            Activation::Applied,
            Activation::NextTurn,
            Activation::RestartRequired,
        ] {
            assert_eq!(Activation::parse(activation.as_str()), Some(activation));
        }
        assert_eq!(Activation::parse("APPLIED"), None);
    }
}
