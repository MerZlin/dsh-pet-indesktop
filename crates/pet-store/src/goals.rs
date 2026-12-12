use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use pet_kernel::canonical::payload_digest;
use pet_kernel::time::now_rfc3339_millis;

use crate::{classify_sqlite, StoreError};

pub fn ensure_schema(connection: &Connection) -> Result<(), StoreError> {
    connection
        .execute_batch(
            "CREATE TABLE IF NOT EXISTS harness_goal (
            goal_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, document TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS harness_goal_events (
            mutation_id TEXT PRIMARY KEY, goal_id TEXT NOT NULL, revision INTEGER NOT NULL,
            request_digest TEXT NOT NULL, document TEXT NOT NULL, recorded_at TEXT NOT NULL
        );",
        )
        .map_err(|error| classify_sqlite(&error))
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct GoalRow {
    pub goal_id: String,
    pub revision: u64,
    pub document: Value,
}

pub fn read(connection: &Connection, id: &str) -> Result<Option<GoalRow>, StoreError> {
    let row: Option<(u64, String)> = connection
        .query_row(
            "SELECT revision, document FROM harness_goal WHERE goal_id=?1",
            [id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    row.map(|(revision, text)| {
        serde_json::from_str(&text)
            .map(|document| GoalRow {
                goal_id: id.into(),
                revision,
                document,
            })
            .map_err(|error| StoreError::IllegalState(error.to_string()))
    })
    .transpose()
}

pub struct TurnStart<'a> {
    pub turn_id: &'a str,
    pub session_id: &'a str,
    pub branch_id: &'a str,
    pub submission_id: Option<&'a str>,
    pub started_at: &'a str,
}

fn save_in(
    connection: &Connection,
    id: &str,
    expected: Option<u64>,
    mutation: &str,
    document: &Value,
) -> Result<bool, StoreError> {
    if id.trim().is_empty() || mutation.trim().is_empty() || !document.is_object() {
        return Err(StoreError::IllegalState(
            "goal id, mutation id and object are required".into(),
        ));
    }
    let digest =
        payload_digest(&serde_json::json!({"id":id,"expected":expected,"document":document}))
            .map_err(|error| StoreError::IllegalState(error.to_string()))?;
    let prior: Option<String> = connection
        .query_row(
            "SELECT request_digest FROM harness_goal_events WHERE mutation_id=?1",
            [mutation],
            |row| row.get(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some(prior) = prior {
        if prior != digest {
            return Err(StoreError::IllegalState("goal mutation conflict".into()));
        }
        return Ok(true);
    }
    let current = read(connection, id)?;
    if current.as_ref().map(|row| row.revision) != expected {
        return Ok(false);
    }
    let revision = expected
        .unwrap_or(0)
        .checked_add(1)
        .ok_or_else(|| StoreError::IllegalState("goal revision exhausted".into()))?;
    let text = serde_json::to_string(document)
        .map_err(|error| StoreError::IllegalState(error.to_string()))?;
    connection.execute(
        "INSERT INTO harness_goal VALUES (?1,?2,?3) ON CONFLICT(goal_id) DO UPDATE SET revision=excluded.revision,document=excluded.document",
        params![id, revision, text],
    ).map_err(|error| classify_sqlite(&error))?;
    connection
        .execute(
            "INSERT INTO harness_goal_events VALUES (?1,?2,?3,?4,?5,?6)",
            params![mutation, id, revision, digest, text, now_rfc3339_millis()],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(true)
}

pub fn save(
    connection: &mut Connection,
    id: &str,
    expected: Option<u64>,
    mutation: &str,
    document: Value,
) -> Result<bool, StoreError> {
    let transaction = connection
        .transaction()
        .map_err(|error| classify_sqlite(&error))?;
    let saved = save_in(&transaction, id, expected, mutation, &document)?;
    transaction
        .commit()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(saved)
}

/// Admit one continuation: the goal revision and the turn that spends it commit together.
///
/// The turn row is what makes an interrupted admission recoverable: either both rows exist
/// (the turn may have started) or neither does (no reservation was bought). A crash between
/// the two independent writes used to leave a reserved attempt with no turn to settle.
pub fn save_with_turn_start(
    connection: &mut Connection,
    id: &str,
    expected: Option<u64>,
    mutation: &str,
    document: Value,
    turn: TurnStart<'_>,
) -> Result<bool, StoreError> {
    if turn.turn_id.trim().is_empty() || turn.session_id.trim().is_empty() {
        return Err(StoreError::IllegalState(
            "an admitted continuation needs a turn and a session".into(),
        ));
    }
    let transaction = connection
        .transaction()
        .map_err(|error| classify_sqlite(&error))?;
    let saved = save_in(&transaction, id, expected, mutation, &document)?;
    if saved {
        transaction
            .execute(
                "INSERT INTO turns (turn_id, session_id, branch_id, submission_id, started_at) \
                 VALUES (?1, ?2, ?3, ?4, ?5) ON CONFLICT(turn_id) DO NOTHING",
                params![
                    turn.turn_id,
                    turn.session_id,
                    turn.branch_id,
                    turn.submission_id,
                    turn.started_at
                ],
            )
            .map_err(|error| classify_sqlite(&error))?;
    }
    transaction
        .commit()
        .map_err(|error| classify_sqlite(&error))?;
    Ok(saved)
}

/// Every goal record, newest revision of each, bounded by `limit`.
///
/// The page has to show what exists without knowing an id in advance; the filter that matters
/// (this profile's workspace) is applied by the caller, because the store does not own the
/// workspace notion and must not invent a second one.
pub fn list(connection: &Connection, limit: u32) -> Result<Vec<GoalRow>, StoreError> {
    let mut statement = connection
        .prepare("SELECT goal_id, revision, document FROM harness_goal ORDER BY goal_id LIMIT ?1")
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([limit as i64], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, u64>(1)?,
                row.get::<_, String>(2)?,
            ))
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    let mut goals = Vec::with_capacity(rows.len());
    for (goal_id, revision, text) in rows {
        goals.push(GoalRow {
            goal_id,
            revision,
            document: serde_json::from_str(&text)
                .map_err(|error| StoreError::IllegalState(error.to_string()))?,
        });
    }
    Ok(goals)
}

/// Goals belonging to one workspace, newest revision of each, bounded by `limit`.
///
/// The filter belongs here, not after a global `ORDER BY goal_id LIMIT`: a global page can
/// hide this workspace's goal behind 200 goals that belong elsewhere.
pub fn list_for_workspace(
    connection: &Connection,
    workspace_id: &str,
    limit: u32,
) -> Result<Vec<GoalRow>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT goal_id, revision, document FROM harness_goal \
             WHERE json_extract(document, '$.workspaceId') = ?1 \
             ORDER BY goal_id LIMIT ?2",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(params![workspace_id, limit as i64], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, u64>(1)?,
                row.get::<_, String>(2)?,
            ))
        })
        .map_err(|error| classify_sqlite(&error))?
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .map_err(|error| classify_sqlite(&error))?;
    let mut goals = Vec::with_capacity(rows.len());
    for (goal_id, revision, text) in rows {
        goals.push(GoalRow {
            goal_id,
            revision,
            document: serde_json::from_str(&text)
                .map_err(|error| StoreError::IllegalState(error.to_string()))?,
        });
    }
    Ok(goals)
}

pub fn events(connection: &Connection, id: &str) -> Result<Vec<GoalRow>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT revision,document FROM harness_goal_events WHERE goal_id=?1 ORDER BY revision",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([id], |row| {
            Ok((row.get::<_, u64>(0)?, row.get::<_, String>(1)?))
        })
        .map_err(|error| classify_sqlite(&error))?;
    rows.map(|row| {
        let (revision, text) = row.map_err(|error| classify_sqlite(&error))?;
        let document = serde_json::from_str(&text)
            .map_err(|error| StoreError::IllegalState(error.to_string()))?;
        Ok(GoalRow {
            goal_id: id.into(),
            revision,
            document,
        })
    })
    .collect()
}
