//! H's durable refusal of one C4 source row whose registered original it read and proved
//! wrong.
//!
//! The record is an audit row, never a second copy of the event: the real `events.row_id`
//! plus the owning profile/backend/session, which is what cleanup needs to decide that the
//! row can no longer be named by any proof. It also carries the source's own `eventId`,
//! `sequence` and `branch`, because those are what let the authority name the refusal back
//! to the client after retention has pruned the event row; without them the refused source
//! would stay in a client cache with no fact that could ever remove it. The partial unique
//! index declared in [`crate::schema::C4_SOURCE_REVOCATION_SCHEMA_SQL`] makes repeated
//! observation of the same source one row.
//!
//! Lookups fail closed: a query error is an error, never "not revoked".

use pet_kernel::Identity;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::json;

use crate::{classify_sqlite, StoreError};

pub const KIND: &str = "c4_source_original_mismatch_v1";

/// The wire reason on `historyMemorySources.authority.rejectedSources`.
pub(super) const REASON: &str = "original-mismatch";

/// One refusal, as the client can act on it: the source it names and why.
#[derive(Debug, PartialEq, Eq)]
pub(super) struct Revoked {
    pub event_id: String,
    pub sequence: u64,
    pub branch: String,
}

/// The seam between "this transaction holds a newly observed refusal" and its commit.
///
/// A test arms it to prove the refusal is invisible to every other connection until the
/// same writer transaction that read the bytes commits.
pub const C4_SOURCE_REVOCATION_BEFORE_COMMIT: &str = "store.c4_source_revocation.before_commit";

/// One cleanup call deletes at most this many refusals.
pub(super) const CLEANUP_LIMIT: usize = 64;

pub(super) fn revoked(
    connection: &Connection,
    profile_id: &str,
    source_row_id: i64,
) -> Result<bool, StoreError> {
    connection
        .query_row(
            "SELECT 1 FROM recovery_audit WHERE kind=?1 \
             AND json_extract(detail,'$.sourceRowId')=?2 \
             AND (json_extract(detail,'$.profileId') IS NULL \
                  OR json_extract(detail,'$.profileId')=?3) LIMIT 1",
            params![KIND, source_row_id, profile_id],
            |_| Ok(()),
        )
        .optional()
        .map(|found| found.is_some())
        .map_err(|error| classify_sqlite(&error))
}

pub(super) fn record(
    connection: &Connection,
    identity: &Identity,
    source_row_id: i64,
    event_id: &str,
    sequence: u64,
    branch: &str,
) -> Result<(), StoreError> {
    let detail = json!({
        "sourceRowId": source_row_id,
        "profileId": identity.profile_id,
        "backendId": identity.backend_id,
        "sessionId": identity.session_id,
        "eventId": event_id,
        "sequence": sequence,
        "branch": branch,
    });
    // The conflict target is the exact partial key: a different constraint failure (for
    // example a legacy trigger that ignores the insert) is not a successful observation.
    let changed = connection
        .execute(
            "INSERT INTO recovery_audit (at, kind, detail) VALUES (?1, ?2, ?3) \
             ON CONFLICT (json_extract(detail,'$.sourceRowId')) \
             WHERE kind='c4_source_original_mismatch_v1' DO NOTHING",
            params![
                pet_kernel::time::now_rfc3339_millis(),
                KIND,
                serde_json::to_string(&detail)
                    .expect("C4 source revocation detail is serializable")
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    if changed == 0 && !revoked(connection, &identity.profile_id, source_row_id)? {
        return Err(StoreError::IllegalState(format!(
            "C4 source refusal for row {source_row_id} was not written and is not present"
        )));
    }
    Ok(())
}

/// The refusals this profile/session/backend can still act on, oldest first.
///
/// Bounded by `limit`; the caller chooses it. Only records that carry a usable source
/// identity are returned — a record written before this batch stored the row id alone, and
/// an identity that cannot be read is not guessed from the event table (the row may be
/// pruned, and the guess would be a second source of truth). Such a record still refuses
/// the source; it just cannot be named back, so a client keeps its cached candidate.
pub(super) fn listed(
    connection: &Connection,
    identity: &Identity,
    limit: usize,
) -> Result<Vec<Revoked>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT json_extract(detail,'$.eventId'), json_extract(detail,'$.sequence'), \
                    json_extract(detail,'$.branch') \
             FROM recovery_audit \
             WHERE kind=?1 AND json_extract(detail,'$.profileId')=?2 \
               AND json_extract(detail,'$.sessionId')=?3 \
               AND json_extract(detail,'$.backendId')=?4 \
               AND json_type(detail,'$.eventId')='text' \
               AND json_extract(detail,'$.eventId')<>'' \
               AND json_type(detail,'$.sequence')='integer' \
               AND json_extract(detail,'$.sequence')>0 \
               AND json_type(detail,'$.branch')='text' \
               AND json_extract(detail,'$.branch')<>'' \
             ORDER BY audit_id LIMIT ?5",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(
            params![
                KIND,
                &identity.profile_id,
                &identity.session_id,
                &identity.backend_id,
                limit as i64
            ],
            |row| {
                // The SQL keeps only positive integers, so the cast cannot lose a sign.
                let sequence: i64 = row.get(1)?;
                Ok(Revoked {
                    event_id: row.get(0)?,
                    sequence: sequence as u64,
                    branch: row.get(2)?,
                })
            },
        )
        .map_err(|error| classify_sqlite(&error))?;
    rows.collect::<Result<Vec<_>, _>>()
        .map_err(|error| classify_sqlite(&error))
}

const EXACT_SQL: &str = "SELECT json_extract(detail,'$.sourceRowId'),
    json_extract(detail,'$.sequence'), json_extract(detail,'$.branch')
    FROM recovery_audit
    WHERE kind='c4_source_original_mismatch_v1'
      AND json_extract(detail,'$.profileId')=?1
      AND json_extract(detail,'$.sessionId')=?2
      AND json_extract(detail,'$.backendId')=?3
      AND json_extract(detail,'$.eventId')=?4
      AND json_type(detail,'$.sourceRowId')='integer'
      AND json_type(detail,'$.sequence')='integer'
      AND json_extract(detail,'$.sequence')>0
      AND json_type(detail,'$.branch')='text'
      AND json_extract(detail,'$.branch')<>'' LIMIT 1";

pub(super) fn exact(
    connection: &Connection,
    scope: &crate::history_proof::Scope<'_>,
    lineage: &[(String, u64)],
    event_id: &str,
) -> Result<Option<Revoked>, StoreError> {
    let identity = scope.identity;
    let found = connection
        .query_row(
            EXACT_SQL,
            params![
                identity.profile_id,
                identity.session_id,
                identity.backend_id,
                event_id
            ],
            |row| {
                Ok((
                    row.get::<_, i64>(0)?,
                    row.get::<_, u64>(1)?,
                    row.get::<_, String>(2)?,
                ))
            },
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(found.and_then(|(row_id, sequence, branch)| {
        (scope.contains(row_id)
            && lineage
                .iter()
                .any(|(member, through)| member == &branch && sequence <= *through))
        .then(|| Revoked {
            event_id: event_id.to_owned(),
            sequence,
            branch,
        })
    }))
}

/// Removes refusals whose source can no longer be named by any proof in this store.
///
/// The only two facts that prove that are the session's own invalidation records:
/// `deleted` means the whole history is gone, and `floor >= sourceRowId` means the row is
/// outside every future `Scope::contains` (the same test a proof is verified against).
/// A clear alone is not used as a guess: the watermark is the newest row that existed
/// then, so a row above it keeps its refusal. Malformed details never join and therefore
/// stay (fail closed). Returns how many rows were removed.
pub(super) fn cleanup(
    connection: &Connection,
    profile_id: &str,
    limit: usize,
) -> Result<usize, StoreError> {
    let audit_ids: Vec<i64> = {
        let mut statement = connection
            .prepare(
                "SELECT a.audit_id FROM recovery_audit a JOIN history_boundaries b
                   ON b.profile_id=?3
                  AND b.session_id=json_extract(a.detail,'$.sessionId')
                  AND b.backend_id=json_extract(a.detail,'$.backendId')
                 WHERE a.kind=?1
                   AND json_type(a.detail,'$.sourceRowId')='integer'
                   AND json_extract(a.detail,'$.sourceRowId')>0
                   AND json_type(a.detail,'$.sessionId')='text'
                   AND json_extract(a.detail,'$.sessionId')<>''
                   AND json_type(a.detail,'$.backendId')='text'
                   AND json_extract(a.detail,'$.backendId')<>''
                   AND json_type(a.detail,'$.profileId')='text'
                   AND json_extract(a.detail,'$.profileId')=?3
                   AND (b.deleted=1 OR b.floor>=json_extract(a.detail,'$.sourceRowId'))
                 ORDER BY a.audit_id LIMIT ?2",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(params![KIND, limit as i64, profile_id], |row| {
                row.get::<_, i64>(0)
            })
            .map_err(|error| classify_sqlite(&error))?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|error| classify_sqlite(&error))?
    };
    let mut removed = 0;
    for audit_id in audit_ids {
        removed += connection
            .execute(
                "DELETE FROM recovery_audit WHERE audit_id=?1 AND kind=?2",
                params![audit_id, KIND],
            )
            .map_err(|error| classify_sqlite(&error))?;
    }
    Ok(removed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;
    use serde_json::{json, Value};

    fn db() -> Connection {
        let db = Connection::open_in_memory().expect("memory db");
        db.execute_batch(
            "CREATE TABLE recovery_audit (
                 audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                 at TEXT NOT NULL,
                 kind TEXT NOT NULL,
                 detail TEXT NOT NULL
             );",
        )
        .expect("audit table");
        db.execute_batch(crate::schema::HISTORY_VIEW_SQL)
            .expect("history view");
        db.execute_batch(crate::schema::C4_SOURCE_REVOCATION_SCHEMA_SQL)
            .expect("revocation index");
        db
    }

    fn identity() -> Identity {
        Identity::new(
            "profile:p",
            "instance:i",
            1,
            "backend:b",
            "session:s",
            "branch:main",
        )
    }

    fn boundary(
        db: &Connection,
        profile: &str,
        session: &str,
        backend: &str,
        floor: i64,
        deleted: bool,
    ) {
        db.execute(
            "INSERT INTO recovery_audit (at, kind, detail) VALUES ('t', ?1, ?2)",
            params![
                "history_memory_invalidated",
                json!({
                    "sessionId": session,
                    "profileId": profile,
                    "backendId": backend,
                    "throughRowId": floor,
                    "mode": if deleted { "delete" } else { "clear" },
                    "branchCutoffs": {},
                })
                .to_string()
            ],
        )
        .expect("boundary");
    }

    fn raw(db: &Connection, detail: Value) {
        db.execute(
            "INSERT INTO recovery_audit (at, kind, detail) VALUES ('t', ?1, ?2)",
            params![KIND, detail.to_string()],
        )
        .expect("raw audit");
    }

    #[test]
    fn recording_twice_writes_one_row_and_verifies_the_key() {
        let db = db();
        let identity = identity();
        record(&db, &identity, 7, "event:a", 3, "branch:main").expect("first record");
        record(&db, &identity, 7, "event:a", 3, "branch:main").expect("duplicate record");
        let count: i64 = db
            .query_row(
                "SELECT COUNT(*) FROM recovery_audit WHERE kind=?1",
                [KIND],
                |row| row.get(0),
            )
            .expect("count");
        assert_eq!(count, 1);
        assert!(revoked(&db, "profile:p", 7).expect("lookup"));
        assert!(!revoked(&db, "profile:q", 7).expect("foreign profile is not this refusal"));
    }

    #[test]
    fn an_ignored_insert_is_an_error_not_a_silent_success() {
        let db = db();
        boundary(&db, "profile:p", "session:s", "backend:b", 100, false);
        db.execute_batch(
            "CREATE TRIGGER swallow_c4_refusal BEFORE INSERT ON recovery_audit
             WHEN NEW.kind = 'c4_source_original_mismatch_v1'
             BEGIN SELECT RAISE(IGNORE); END;",
        )
        .expect("swallowing trigger");
        let error = record(&db, &identity(), 9, "event:a", 1, "branch:main")
            .expect_err("a zero-row insert with no existing refusal is not success");
        assert!(error.to_string().contains("was not written"), "{error}");
    }

    #[test]
    fn cleanup_requires_the_store_profile_and_a_valid_positive_row() {
        let db = db();
        boundary(&db, "profile:p", "session:s", "backend:b", 100, false);
        record(&db, &identity(), 5, "event:a", 1, "branch:main").expect("valid refusal");
        raw(
            &db,
            json!({"sourceRowId": -1, "profileId": "profile:p",
                        "sessionId": "session:s", "backendId": "backend:b"}),
        );
        raw(
            &db,
            json!({"sourceRowId": 1.5, "profileId": "profile:p",
                        "sessionId": "session:s", "backendId": "backend:b"}),
        );
        raw(
            &db,
            json!({"sourceRowId": 6, "profileId": "profile:p",
                        "sessionId": "", "backendId": "backend:b"}),
        );
        raw(
            &db,
            json!({"sourceRowId": 7, "profileId": "profile:p",
                        "sessionId": "session:s", "backendId": ""}),
        );
        raw(
            &db,
            json!({"sourceRowId": 8, "sessionId": "session:s", "backendId": "backend:b"}),
        );
        raw(
            &db,
            json!({"sourceRowId": 9, "profileId": "profile:q",
                        "sessionId": "session:s", "backendId": "backend:b"}),
        );
        raw(
            &db,
            json!({"sourceRowId": "10", "profileId": "profile:p",
                        "sessionId": "session:s", "backendId": "backend:b"}),
        );

        assert_eq!(cleanup(&db, "profile:q", 64).expect("foreign cleanup"), 0);
        assert!(revoked(&db, "profile:p", 5).expect("lookup"));
        assert_eq!(cleanup(&db, "profile:p", 64).expect("own cleanup"), 1);
        assert!(!revoked(&db, "profile:p", 5).expect("lookup"));
        let remaining: i64 = db
            .query_row(
                "SELECT COUNT(*) FROM recovery_audit WHERE kind=?1",
                [KIND],
                |row| row.get(0),
            )
            .expect("count");
        assert_eq!(remaining, 7, "malformed/foreign details are never cleaned");
    }

    #[test]
    fn cleanup_is_bounded_per_call_and_honours_the_delete_flag() {
        let db = db();
        boundary(&db, "profile:p", "session:s", "backend:b", 0, true);
        for row in 1..=3 {
            record(
                &db,
                &identity(),
                row,
                &format!("event:{row}"),
                row as u64,
                "branch:main",
            )
            .expect("record");
        }
        assert_eq!(
            cleanup(&db, "profile:p", 2).expect("first bounded cleanup"),
            2
        );
        assert_eq!(
            cleanup(&db, "profile:p", 2).expect("second bounded cleanup"),
            1
        );
        assert_eq!(cleanup(&db, "profile:p", 2).expect("drained"), 0);
    }

    #[test]
    fn exact_event_query_plan_uses_the_scope_index() {
        let db = db();
        let plan: String = db
            .query_row(
                &format!("EXPLAIN QUERY PLAN {EXACT_SQL}"),
                params!["profile:p", "session:s", "backend:b", "event:deep"],
                |row| row.get(3),
            )
            .expect("plan");
        assert!(plan.contains("c4_source_original_mismatch_event"), "{plan}");
    }

    #[test]
    fn listed_names_only_usable_records_of_this_scope_in_order_and_within_the_cap() {
        let db = db();
        let identity = identity();
        record(&db, &identity, 4, "event:four", 4, "branch:main").expect("record");
        record(&db, &identity, 9, "event:nine", 9, "branch:child").expect("record");
        // A record from before this batch, and records of other scopes, name nothing.
        raw(
            &db,
            json!({"sourceRowId": 11, "profileId": "profile:p",
                        "sessionId": "session:s", "backendId": "backend:b"}),
        );
        raw(
            &db,
            json!({"sourceRowId": 12, "profileId": "profile:p",
                        "sessionId": "session:s", "backendId": "backend:p",
                        "eventId": "event:twelve", "sequence": 12, "branch": "branch:main"}),
        );
        raw(
            &db,
            json!({"sourceRowId": 13, "profileId": "profile:q",
                        "sessionId": "session:s", "backendId": "backend:b",
                        "eventId": "event:thirteen", "sequence": 13, "branch": "branch:main"}),
        );
        raw(
            &db,
            json!({"sourceRowId": 14, "profileId": "profile:p",
                        "sessionId": "session:s", "backendId": "backend:b",
                        "eventId": "", "sequence": 14, "branch": "branch:main"}),
        );
        raw(
            &db,
            json!({"sourceRowId": 15, "profileId": "profile:p",
                        "sessionId": "session:s", "backendId": "backend:b",
                        "eventId": "event:fifteen", "sequence": 0, "branch": "branch:main"}),
        );

        assert_eq!(
            listed(&db, &identity, 8).expect("listing"),
            vec![
                Revoked {
                    event_id: "event:four".into(),
                    sequence: 4,
                    branch: "branch:main".into(),
                },
                Revoked {
                    event_id: "event:nine".into(),
                    sequence: 9,
                    branch: "branch:child".into(),
                },
            ]
        );
        assert_eq!(listed(&db, &identity, 1).expect("bounded listing").len(), 1);
        assert!(listed(&db, &identity, 0).expect("empty cap").is_empty());
    }
}
