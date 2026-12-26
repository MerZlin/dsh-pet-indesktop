//! Read-only persistent queries over `/btw` side-question events.
//!
//! Side-question lifecycle facts live in the ordinary event log. The harness needs a
//! narrow read path for two decisions that must survive process restart and the bounded
//! in-memory finished ledger: whether a visible id already occupied a `(session, branch)`
//! scope, and what terminal status an earlier request in the session reached. Nothing
//! here writes or decodes whole envelopes.

use pet_kernel::event::Category;
use pet_kernel::ids::Identity;

use crate::error::{classify_sqlite, StoreError};
use crate::{ReadCounters, Store};

/// One persisted side-question event, as the lifecycle queries see it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SideQuestionEventRow {
    pub row_id: u64,
    pub branch_id: String,
    pub event_id: String,
    pub status: String,
    pub published: bool,
}

fn side_question_categories() -> [&'static str; 4] {
    [
        crate::recovery::category_name(Category::SideQuestionStarted),
        crate::recovery::category_name(Category::SideQuestionCompleted),
        crate::recovery::category_name(Category::SideQuestionFailed),
        crate::recovery::category_name(Category::SideQuestionCancelled),
    ]
}

impl Store {
    fn read_side_question_rows(
        &self,
        identity: &Identity,
        branch_id: Option<&str>,
        side_question_id: &str,
    ) -> Result<Vec<SideQuestionEventRow>, StoreError> {
        let categories = side_question_categories();
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT row_id, branch_id, event_id, \
                        COALESCE(json_extract(envelope, '$.payload.status'), ''), \
                        published_at IS NOT NULL \
                 FROM events \
                 WHERE session_id = ?1 \
                   AND (?2 IS NULL OR branch_id = ?2) \
                   AND category IN (?3, ?4, ?5, ?6) \
                   AND json_extract(envelope, '$.identity.profileId') = ?7 \
                   AND json_extract(envelope, '$.identity.backendId') = ?8 \
                   AND json_extract(envelope, '$.payload.sideQuestionId') = ?9 \
                 ORDER BY row_id",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![
                    identity.session_id,
                    branch_id,
                    categories[0],
                    categories[1],
                    categories[2],
                    categories[3],
                    identity.profile_id,
                    identity.backend_id,
                    side_question_id
                ],
                |row| {
                    Ok((
                        row.get::<_, i64>(0)?,
                        row.get::<_, String>(1)?,
                        row.get::<_, String>(2)?,
                        row.get::<_, String>(3)?,
                        row.get::<_, i64>(4)?,
                    ))
                },
            )
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        ReadCounters::add(&self.inner.read_counters.event_rows, rows.len());
        Ok(rows
            .into_iter()
            .map(
                |(row_id, branch_id, event_id, status, published)| SideQuestionEventRow {
                    row_id: row_id.max(0) as u64,
                    branch_id,
                    event_id,
                    status,
                    published: published != 0,
                },
            )
            .collect())
    }

    /// Persisted side-question events for one id in exactly one `(session, branch)` scope.
    pub fn side_question_events_in_branch(
        &self,
        identity: &Identity,
        side_question_id: &str,
    ) -> Result<Vec<SideQuestionEventRow>, StoreError> {
        self.read_side_question_rows(
            identity,
            Some(identity.branch_id.as_str()),
            side_question_id,
        )
    }

    /// Persisted side-question events for one id across every branch of one session.
    pub fn side_question_events_in_session(
        &self,
        identity: &Identity,
        side_question_id: &str,
    ) -> Result<Vec<SideQuestionEventRow>, StoreError> {
        self.read_side_question_rows(identity, None, side_question_id)
    }

    /// Whether any durable side-question event already occupies this `(session, branch, id)`
    /// scope, published or not.
    pub fn side_question_scope_has_event(
        &self,
        identity: &Identity,
        side_question_id: &str,
    ) -> Result<bool, StoreError> {
        let categories = side_question_categories();
        let reader = self.reader()?;
        reader
            .query_row(
                "SELECT EXISTS( \
                   SELECT 1 FROM events \
                   WHERE session_id = ?1 AND branch_id = ?2 \
                     AND category IN (?3, ?4, ?5, ?6) \
                     AND json_extract(envelope, '$.identity.profileId') = ?7 \
                     AND json_extract(envelope, '$.identity.backendId') = ?8 \
                     AND json_extract(envelope, '$.payload.sideQuestionId') = ?9 \
                 )",
                rusqlite::params![
                    identity.session_id,
                    identity.branch_id,
                    categories[0],
                    categories[1],
                    categories[2],
                    categories[3],
                    identity.profile_id,
                    identity.backend_id,
                    side_question_id
                ],
                |row| row.get::<_, i64>(0),
            )
            .map(|found| found != 0)
            .map_err(|error| classify_sqlite(&error))
    }
}

impl Store {
    /// The next attempt number from the durable acceptance ledger, including failed and
    /// cancelled attempts. Unlike the event log, this ledger is outside retention pruning.
    pub fn next_side_conversation_revision(
        &self,
        identity: &Identity,
        submission_prefix: &str,
    ) -> Result<u64, StoreError> {
        let reader = self.reader()?;
        let attempted: i64 = reader
            .query_row(
                "SELECT COUNT(*) FROM acceptances \
                 WHERE profile_id = ?1 AND backend_id = ?2 \
                   AND session_id = ?3 AND branch_id = ?4 \
                   AND substr(submission_id, 1, ?6) = ?5",
                rusqlite::params![
                    identity.profile_id,
                    identity.backend_id,
                    identity.session_id,
                    identity.branch_id,
                    submission_prefix,
                    submission_prefix.len() as i64,
                ],
                |row| row.get(0),
            )
            .map_err(|error| classify_sqlite(&error))?;
        Ok(attempted.max(0) as u64 + 1)
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct SideConversationEvent {
    pub row_id: u64,
    pub status: String,
    pub payload: serde_json::Value,
}

impl Store {
    pub fn side_conversation_events(
        &self,
        identity: &Identity,
        side_conversation_id: &str,
    ) -> Result<Vec<SideConversationEvent>, StoreError> {
        let categories = side_question_categories();
        let reader = self.reader()?;
        let mut statement = reader
            .prepare(
                "SELECT row_id, envelope FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 \
                   AND category IN (?3, ?4, ?5, ?6) \
                   AND json_extract(envelope, '$.identity.profileId') = ?7 \
                   AND json_extract(envelope, '$.identity.backendId') = ?8 \
                   AND json_extract(envelope, '$.payload.sideConversationId') = ?9 \
                 ORDER BY row_id",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![
                    identity.session_id,
                    identity.branch_id,
                    categories[0],
                    categories[1],
                    categories[2],
                    categories[3],
                    identity.profile_id,
                    identity.backend_id,
                    side_conversation_id,
                ],
                |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)),
            )
            .map_err(|error| classify_sqlite(&error))?
            .collect::<Result<Vec<_>, rusqlite::Error>>()
            .map_err(|error| classify_sqlite(&error))?;
        ReadCounters::add(&self.inner.read_counters.event_rows, rows.len());
        rows.into_iter()
            .map(|(row_id, envelope)| {
                let value: serde_json::Value =
                    serde_json::from_str(&envelope).map_err(|error| {
                        StoreError::IllegalState(format!(
                            "side conversation event {row_id} is not readable: {error}"
                        ))
                    })?;
                Ok(SideConversationEvent {
                    row_id: row_id.max(0) as u64,
                    status: value
                        .pointer("/payload/status")
                        .and_then(serde_json::Value::as_str)
                        .unwrap_or_default()
                        .to_string(),
                    payload: value
                        .get("payload")
                        .cloned()
                        .unwrap_or(serde_json::Value::Null),
                })
            })
            .collect()
    }
}
