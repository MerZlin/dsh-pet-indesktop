//! Durable parent–child task facts (D6, design §16.3).
//!
//! A child task is an independent turn with its own session, its own cancel scope and its
//! own budget reservation, and the parent merges its result serially. Three facts have to
//! outlive the process, and none of them is an event:
//!
//! * **The spawn** — who asked for which child, in which workspace mode, with which
//!   reservation. This is what makes a restart able to answer "was there a child that had
//!   already started?" without guessing. A child in `spawned`/`running` when the process
//!   died is a **side effect of unknown state**, and the rule (`FEIYU-T0-AGENT-DESIGN.md`
//!   §16.3) is that it is never re-run automatically.
//! * **The result, by revision** — the dedupe key is the primary key:
//!   `(task_id, result_revision)`. A duplicate delivery is an insert that changes nothing
//!   rather than a second row, so "consumed once" is a property of the store, not of the
//!   caller's memory.
//! * **The consumption receipt** — `consumed_at` is set when the parent folds the result
//!   into its delivery. A result that arrives after the parent's own terminal is left
//!   unconsumed on purpose: it is audited, never merged.
//!
//! Why not an event: the event stream is the turn's own history and is subject to the
//! retention window (`pet-store::retention`). A task that was still running when the
//! window pruned is exactly the fact a restart must not lose, so these tables live beside
//! `memory_entries` — a fact domain of their own, written on the same single writer thread.
//!
//! Additive in the same sense memory is: a build that never reads these tables ignores
//! them, and no existing row changes meaning, so `format_version` holds.

use rusqlite::Connection;

use crate::error::{classify_sqlite, StoreError};

pub const SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS task_children (
    task_id TEXT PRIMARY KEY,
    parent_turn_id TEXT NOT NULL,
    parent_session_id TEXT NOT NULL,
    child_session_id TEXT NOT NULL,
    workspace_mode TEXT NOT NULL,
    allowed_paths TEXT NOT NULL,
    reserved_requests INTEGER NOT NULL,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- F2 §13.1: the execution-time snapshot. Nullable on purpose — a row written before these
    -- columns existed (or a spawn without a role) reads as **unknown**, and history is never
    -- back-filled from the current role directory.
    role_id TEXT,
    role_name TEXT,
    role_kind TEXT,
    -- The model the role was **configured** with at spawn. It is a different fact from the
    -- identity the child really ran with (`model_*` below): in F2 Task 1 they differ on
    -- purpose, and history must be able to say both without picking one.
    role_model_connection_id TEXT,
    role_model_id TEXT,
    model_provider TEXT,
    model_connection_id TEXT,
    model_id TEXT,
    model_protocol TEXT,
    config_revision INTEGER,
    -- F3 durable lifecycle: which run of this child the row describes. `1` is the spawn, and
    -- every admitted resume adds one inside the admission transaction. `0` is the compatibility
    -- reading: a row written before this column existed belongs to no provable run, so it is
    -- never resumed (see `begin_run`).
    run_generation INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS task_children_parent ON task_children(parent_turn_id);
CREATE TABLE IF NOT EXISTS task_results (
    task_id TEXT NOT NULL,
    parent_turn_id TEXT NOT NULL,
    result_revision INTEGER NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    result_ref TEXT NOT NULL,
    artifact_refs TEXT NOT NULL,
    verification_state TEXT NOT NULL,
    base_digest TEXT NOT NULL,
    changed_paths TEXT NOT NULL,
    requests_used INTEGER NOT NULL,
    recorded_at TEXT NOT NULL,
    consumed_at TEXT,
    PRIMARY KEY (task_id, result_revision)
);
CREATE INDEX IF NOT EXISTS task_results_parent ON task_results(parent_turn_id);
"#;

pub fn ensure_schema(connection: &Connection) -> Result<(), StoreError> {
    connection
        .execute_batch(SCHEMA_SQL)
        .map_err(|error| classify_sqlite(&error))?;
    // Additive and guarded (§16.3 T2): whether a result has entered the parent's **context**
    // is a different fact from whether it has been merged into the workspace
    // (`consumed_at`), and a request that failed taught the model nothing — so the two
    // timestamps cannot be one column. A store created before this build keeps every row.
    if !crate::rewind::has_column(connection, "task_results", CONTEXT_ACCEPTED_COLUMN)? {
        connection
            .execute_batch("ALTER TABLE task_results ADD COLUMN context_accepted_at TEXT")
            .map_err(|error| classify_sqlite(&error))?;
    }
    // F3B C3 review: the durable **success** credential of a merge. Additive and guarded for the
    // same reason as the line above — an old store keeps every row, and a row from before this
    // column reads `NULL` = "no successful merge recorded", which is the safe reading: the
    // history is then derived from nothing rather than from a claim that may have been rolled
    // back.
    if !crate::rewind::has_column(connection, "task_results", "merge_committed_at")? {
        connection
            .execute_batch("ALTER TABLE task_results ADD COLUMN merge_committed_at TEXT")
            .map_err(|error| classify_sqlite(&error))?;
    }
    // F3B C3 compatibility: the claim **generation**. A row from before this column has
    // `consumed_at` and nothing else, and the store cannot say whether that claim was a
    // completed merge from an older build or a residue — so it reads as legacy and is never
    // adopted. No backfill: guessing here would re-merge work that may already be in the tree.
    if !crate::rewind::has_column(connection, "task_results", "merge_claim_at")? {
        connection
            .execute_batch("ALTER TABLE task_results ADD COLUMN merge_claim_at TEXT")
            .map_err(|error| classify_sqlite(&error))?;
    }
    // F2 §13.1: the role and the identity a child really ran with. Additive and guarded, one
    // column at a time: a store created before this build keeps every row, and each of those
    // rows reads its new columns as `NULL` = unknown (never as "no role").
    for (column, kind) in CHILD_SNAPSHOT_COLUMNS {
        if !crate::rewind::has_column(connection, "task_children", column)? {
            connection
                .execute_batch(&format!(
                    "ALTER TABLE task_children ADD COLUMN {column} {kind}"
                ))
                .map_err(|error| classify_sqlite(&error))?;
        }
    }
    // F3 durable lifecycle: the run a row describes. Additive and guarded like the columns above.
    //
    // The default is `0` on purpose, and it is not back-filled: a row written before this column
    // existed cannot be attributed to a run, and a manufactured `1` would let a resume write its
    // outcome at the same revision the earlier run already used — losing the new run's result
    // while claiming success. `0` therefore means "no provable run", and `begin_run` refuses to
    // start a new one from it.
    if !crate::rewind::has_column(connection, "task_children", RUN_GENERATION_COLUMN)? {
        connection
            .execute_batch(
                "ALTER TABLE task_children ADD COLUMN run_generation INTEGER NOT NULL DEFAULT 0",
            )
            .map_err(|error| classify_sqlite(&error))?;
    }
    Ok(())
}

/// The snapshot columns, in the order `CHILD_COLUMNS` reads them, with their SQL types.
///
/// `config_revision` stays nullable: "which revision were these facts read from" is a real
/// fact for a new row and genuinely unknown for an old one, and `0` would claim a revision
/// that never existed.
const CHILD_SNAPSHOT_COLUMNS: &[(&str, &str)] = &[
    ("role_id", "TEXT"),
    ("role_name", "TEXT"),
    ("role_kind", "TEXT"),
    ("role_model_connection_id", "TEXT"),
    ("role_model_id", "TEXT"),
    ("model_provider", "TEXT"),
    ("model_connection_id", "TEXT"),
    ("model_id", "TEXT"),
    ("model_protocol", "TEXT"),
    ("config_revision", "INTEGER"),
    // F3 Task 1: the brief a batch child shares with its siblings (JSON: goal/constraints/
    // acceptance). Nullable on purpose — a single spawn has no brief, and a row written before
    // this column existed reads `NULL` = "nothing was recorded", never an empty brief.
    ("brief", "TEXT"),
    // F3 Task 2: the execution target frozen at spawn (JSON: provider/model/protocol/
    // baseUrl/limits/facts). Nullable: a row written before this column existed reads
    // NULL, and a resume of such a row is refused instead of rebuilt from today docs.
    ("exec_snapshot", "TEXT"),
    // F3B Task C1: this child was explicitly detached, so the parent's **normal** end does
    // not wait for it and does not cancel it. Nullable, and NULL reads as "not detached":
    // a row written before this column existed belongs to the old blocking behaviour, which
    // is the safe reading (the parent waited for it then).
    ("detached", "INTEGER"),
    // The **resolved** time bounds a child was started under (milliseconds). Nullable on
    // purpose: a row written before this column existed recorded no bounds, and `NULL` must
    // read as *unknown* — under the current reading `0` means "no total", so writing 0 for
    // "nobody recorded this" would turn every old child into an unbounded one on screen.
    ("wall_clock_ms", "INTEGER"),
    ("tool_time_ms", "INTEGER"),
];

/// One spawned child, as the durable record holds it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskChildRow {
    pub task_id: String,
    pub parent_turn_id: String,
    pub parent_session_id: String,
    pub child_session_id: String,
    pub workspace_mode: String,
    pub allowed_paths: Vec<String>,
    pub reserved_requests: u64,
    pub state: String,
    pub created_at: String,
    pub updated_at: String,
    /// Which role the parent asked for (§13.1). `None` = no role, or a row old enough that
    /// nobody recorded one — a reader cannot tell those apart and must not guess.
    pub role_id: Option<String>,
    pub role_name: Option<String>,
    pub role_kind: Option<String>,
    /// The model the role was **configured** with when the child was spawned. In F2 Task 1 a
    /// role child still runs the parent's provider, so this and `model_*` differ on purpose:
    /// the row states what was asked for *and* what ran.
    pub role_model_connection_id: Option<String>,
    pub role_model_id: Option<String>,
    /// The identity the child **really** ran with: the provider/model its runner was built
    /// from, plus the connection/protocol those resolve to in the committed directory.
    pub model_provider: Option<String>,
    pub model_connection_id: Option<String>,
    pub model_id: Option<String>,
    pub model_protocol: Option<String>,
    /// The `harness.connections` revision the role and connection facts were read from.
    pub config_revision: Option<u64>,
    /// The brief this child shared with the rest of its batch, as JSON
    /// (`{"goal":…,"constraints":[…],"acceptance":[…]}`). `None` = a single spawn, or a row old
    /// enough that nobody recorded one — the two read the same, and neither is ever filled in
    /// from the current configuration.
    pub brief: Option<String>,
    /// The execution target this child was started with (JSON). `None` = a row from
    /// before this column, or a spawn that could not state one; a resume of such a
    /// child is refused, never guessed.
    pub exec_snapshot: Option<String>,
    /// Was this child **explicitly detached** at spawn (F3B Task C1)?
    ///
    /// The durable half of "the parent's normal end does not wait for it". It is the
    /// authorization record too: a detach is only accepted while the fish school is on, so a
    /// row that says `detached` is what the parent's finish is judged on — today's
    /// configuration never decides an already-started child's fate.
    pub detached: bool,
    /// The wall clock this child was **resolved** to at spawn, in milliseconds (`0` = no
    /// total). `None` = the row predates the column: nobody recorded a bound, which is a
    /// different fact from "no total" and must not be rendered as one.
    pub wall_clock_ms: Option<u64>,
    /// The cumulative tool allowance this child was resolved to (`0` = bounded per call by
    /// no progress instead). `None` = not recorded.
    pub tool_time_ms: Option<u64>,
}

/// One delivered result, as the durable record holds it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskResultRow {
    pub task_id: String,
    pub parent_turn_id: String,
    pub result_revision: u64,
    pub kind: String,
    pub summary: String,
    pub result_ref: String,
    pub artifact_refs: String,
    pub verification_state: String,
    pub base_digest: String,
    pub changed_paths: String,
    pub requests_used: u64,
    pub recorded_at: String,
    pub consumed_at: Option<String>,
    /// When this result was **merged into the parent tree**, written only once the whole
    /// commit succeeded (F3B C3 review).
    ///
    /// Why it is not `consumed_at`: a claim can survive a failed commit — the files are rolled
    /// back, the merge did not happen, and the claim release itself can fail — so `consumed_at`
    /// alone would claim a merge that never took place. This column is the durable success
    /// credential: the history (`Merged` events and every fold built on them) is derived from it
    /// and from nothing else. `None` = no successful merge recorded (an old row, or one that was
    /// claimed and then rolled back).
    pub merge_committed_at: Option<String>,
    /// When **this build** claimed this result for a merge (nullable).
    ///
    /// The compatibility fact: a claim written before this column existed (`consumed_at` set,
    /// this NULL) cannot be told apart from a claim that was made and then rolled back — so it is
    /// **never** adopted, rebuilt or re-merged automatically. A row this build claimed always has
    /// it, which is what makes "a residual claim of a failed commit" a distinguishable, retryable
    /// state instead of a guess.
    pub merge_claim_at: Option<String>,
}

const CHILD_COLUMNS: &str = "task_id, parent_turn_id, parent_session_id, child_session_id, \
     workspace_mode, allowed_paths, reserved_requests, state, created_at, updated_at, \
     role_id, role_name, role_kind, role_model_connection_id, role_model_id, \
     model_provider, model_connection_id, model_id, model_protocol, config_revision, brief, \
     exec_snapshot, detached, wall_clock_ms, tool_time_ms";

const RESULT_COLUMNS: &str = "task_id, parent_turn_id, result_revision, kind, summary, \
     result_ref, artifact_refs, verification_state, base_digest, changed_paths, \
     requests_used, recorded_at, consumed_at, merge_committed_at, merge_claim_at";

/// When a result entered the parent's **context** (§16.3 T2).
///
/// Deliberately not [`TaskResultRow::consumed_at`]: that one says the result was folded
/// into the parent's delivery (the merge ran), this one says the parent model was *shown*
/// it. Neither implies the other — a merge can happen without the model ever reading the
/// summary, and a shown result can fail to merge.
const CONTEXT_ACCEPTED_COLUMN: &str = "context_accepted_at";

/// The run a child's row describes (F3 durable lifecycle): `1` at spawn, +1 per admitted resume.
const RUN_GENERATION_COLUMN: &str = "run_generation";

/// The generation a **new** spawn is admitted at.
///
/// Not `0`: that value is reserved for rows written before the column existed, where the store
/// cannot say which run they belong to.
pub const FIRST_RUN_GENERATION: u64 = 1;

fn encode_paths(paths: &[String]) -> String {
    serde_json::to_string(paths).unwrap_or_else(|_| "[]".to_string())
}

fn decode_paths(text: &str) -> Vec<String> {
    serde_json::from_str(text).unwrap_or_default()
}

fn child_from_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<TaskChildRow> {
    Ok(TaskChildRow {
        task_id: row.get(0)?,
        parent_turn_id: row.get(1)?,
        parent_session_id: row.get(2)?,
        child_session_id: row.get(3)?,
        workspace_mode: row.get(4)?,
        allowed_paths: decode_paths(&row.get::<_, String>(5)?),
        reserved_requests: row.get::<_, i64>(6)?.max(0) as u64,
        state: row.get(7)?,
        created_at: row.get(8)?,
        updated_at: row.get(9)?,
        role_id: row.get(10)?,
        role_name: row.get(11)?,
        role_kind: row.get(12)?,
        role_model_connection_id: row.get(13)?,
        role_model_id: row.get(14)?,
        model_provider: row.get(15)?,
        model_connection_id: row.get(16)?,
        model_id: row.get(17)?,
        model_protocol: row.get(18)?,
        config_revision: row
            .get::<_, Option<i64>>(19)?
            .map(|value| value.max(0) as u64),
        brief: row.get(20)?,
        exec_snapshot: row.get(21)?,
        detached: row.get::<_, Option<i64>>(22)?.unwrap_or(0) != 0,
        wall_clock_ms: row
            .get::<_, Option<i64>>(23)?
            .map(|value| value.max(0) as u64),
        tool_time_ms: row
            .get::<_, Option<i64>>(24)?
            .map(|value| value.max(0) as u64),
    })
}

fn result_from_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<TaskResultRow> {
    Ok(TaskResultRow {
        task_id: row.get(0)?,
        parent_turn_id: row.get(1)?,
        result_revision: row.get::<_, i64>(2)?.max(0) as u64,
        kind: row.get(3)?,
        summary: row.get(4)?,
        result_ref: row.get(5)?,
        artifact_refs: row.get(6)?,
        verification_state: row.get(7)?,
        base_digest: row.get(8)?,
        changed_paths: row.get(9)?,
        requests_used: row.get::<_, i64>(10)?.max(0) as u64,
        recorded_at: row.get(11)?,
        consumed_at: row.get(12)?,
        merge_committed_at: row.get(13)?,
        merge_claim_at: row.get(14)?,
    })
}

/// Records a spawn. Returns `false` when the task id already exists, which is how a
/// double `task.spawn` with the same id is refused rather than duplicated.
///
/// The row starts at [`FIRST_RUN_GENERATION`]: a spawn **is** run 1, and every later run is
/// admitted by [`begin_run`], which moves the number inside the same statement that moves the
/// state.
pub fn record_spawn(connection: &Connection, row: &TaskChildRow) -> Result<bool, StoreError> {
    let inserted = connection
        .execute(
            "INSERT OR IGNORE INTO task_children \
             (task_id, parent_turn_id, parent_session_id, child_session_id, workspace_mode, \
              allowed_paths, reserved_requests, state, created_at, updated_at, role_id, \
              role_name, role_kind, role_model_connection_id, role_model_id, \n              model_provider, model_connection_id, model_id, \
              model_protocol, config_revision, brief, exec_snapshot, detached, \
              wall_clock_ms, tool_time_ms, run_generation) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, \
                     ?16, ?17, ?18, ?19, ?20, ?21, ?22, ?23, ?24, ?25, ?26)",
            rusqlite::params![
                row.task_id,
                row.parent_turn_id,
                row.parent_session_id,
                row.child_session_id,
                row.workspace_mode,
                encode_paths(&row.allowed_paths),
                row.reserved_requests as i64,
                row.state,
                row.created_at,
                row.updated_at,
                row.role_id,
                row.role_name,
                row.role_kind,
                row.role_model_connection_id,
                row.role_model_id,
                row.model_provider,
                row.model_connection_id,
                row.model_id,
                row.model_protocol,
                row.config_revision.map(|value| value as i64),
                row.brief,
                row.exec_snapshot,
                if row.detached { 1i64 } else { 0i64 },
                row.wall_clock_ms.map(|value| value as i64),
                row.tool_time_ms.map(|value| value as i64),
                FIRST_RUN_GENERATION as i64,
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(inserted == 1)
}

/// Moves one child to a new state. The state machine only ever moves forward, so an
/// older transition arriving late cannot walk a settled child back to `running`.
///
/// `queued` is one of the states this row can be **in** (F3 Task 2), so it has to be one it can
/// be moved **out of**: without it here, `queued → running` (admission), `queued → settled`
/// (a cancel before start) and `queued → unknown` (a restart) all failed silently — the row kept
/// saying `queued` while the service had already moved on, which is precisely the "durable says
/// one thing, memory says another" this column is supposed to prevent.
///
/// `false` means "this row was not in a state this transition starts from": the caller must
/// treat it as a failed durable write, never as "done".
pub fn set_state(
    connection: &Connection,
    task_id: &str,
    state: &str,
    at: &str,
) -> Result<bool, StoreError> {
    let changed = connection
        .execute(
            "UPDATE task_children SET state = ?2, updated_at = ?3 \
             WHERE task_id = ?1 AND state IN ('spawned', 'queued', 'running')",
            rusqlite::params![task_id, state, at],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(changed == 1)
}

/// Moves one child's state only while the row is still the run the caller holds.
///
/// The generation is part of the guard on purpose: an admission that read generation `N`
/// must not move a row some other admission already advanced to `N+1`. A refused move is
/// `false`, never "written anyway".
pub fn set_state_at_generation(
    connection: &Connection,
    task_id: &str,
    generation: u64,
    state: &str,
    at: &str,
) -> Result<bool, StoreError> {
    let changed = connection
        .execute(
            "UPDATE task_children SET state = ?3, updated_at = ?4 \
             WHERE task_id = ?1 AND run_generation = ?2 AND state IN ('spawned', 'queued', 'running')",
            rusqlite::params![task_id, generation as i64, state, at],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(changed == 1)
}

/// Records one delivered result. The primary key is the dedupe key, so a second delivery
/// of the same `(task_id, result_revision)` inserts nothing and returns `false`.
pub fn record_result(connection: &Connection, row: &TaskResultRow) -> Result<bool, StoreError> {
    let inserted = connection
        .execute(
            "INSERT OR IGNORE INTO task_results \
             (task_id, parent_turn_id, result_revision, kind, summary, result_ref, \
              artifact_refs, verification_state, base_digest, changed_paths, requests_used, \
              recorded_at, consumed_at) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, NULL)",
            rusqlite::params![
                row.task_id,
                row.parent_turn_id,
                row.result_revision as i64,
                row.kind,
                row.summary,
                row.result_ref,
                row.artifact_refs,
                row.verification_state,
                row.base_digest,
                row.changed_paths,
                row.requests_used as i64,
                row.recorded_at,
            ],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(inserted == 1)
}

/// Marks the result as folded into the parent's delivery. Idempotent: the first receipt
/// owns the timestamp.
pub fn mark_consumed(
    connection: &Connection,
    task_id: &str,
    result_revision: u64,
    at: &str,
) -> Result<bool, StoreError> {
    let changed = connection
        .execute(
            "UPDATE task_results SET consumed_at = ?3 \
             WHERE task_id = ?1 AND result_revision = ?2 AND consumed_at IS NULL",
            rusqlite::params![task_id, result_revision as i64, at],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(changed == 1)
}

/// Gives one claim back, so the result can be merged again.
///
/// The inverse of [`mark_consumed`], and it exists for one reason: a merge claims its inputs
/// one after another, and a claim that has to be undone must be undone **in the store too**.
/// Leaving `consumed_at` set while the files went back would refuse every later attempt as
/// "already consumed" — the tree untouched and the work stranded.
///
/// `false` means there was nothing to give back (already unconsumed, or no such revision),
/// which is the state the caller wanted; only an error means the store could not say.
pub fn unmark_consumed(
    connection: &Connection,
    task_id: &str,
    result_revision: u64,
) -> Result<bool, StoreError> {
    let changed = connection
        .execute(
            "UPDATE task_results SET consumed_at = NULL WHERE task_id = ?1 AND result_revision = ?2 AND consumed_at IS NOT NULL",
            rusqlite::params![task_id, result_revision as i64],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(changed == 1)
}

pub fn children_of(
    connection: &Connection,
    parent_turn_id: &str,
) -> Result<Vec<TaskChildRow>, StoreError> {
    let sql = format!(
        "SELECT {CHILD_COLUMNS} FROM task_children WHERE parent_turn_id = ?1 \
         ORDER BY created_at ASC, task_id ASC"
    );
    let mut statement = connection
        .prepare(&sql)
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(rusqlite::params![parent_turn_id], child_from_row)
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row.map_err(|error| classify_sqlite(&error))?);
    }
    Ok(out)
}

/// Children a previous process left in `spawned`/`running`. Each of them is a side effect
/// whose state is unknown, which is why recovery reports them instead of restarting them.
///
/// `queued` is deliberately **not** here: it is not a side effect at all, it is a slot nobody
/// will ever grant. Recovery reads it through [`unsettled_runs`], which returns it together with
/// the run it belonged to and closes it as "never started".
pub fn unsettled(connection: &Connection) -> Result<Vec<TaskChildRow>, StoreError> {
    let sql = format!(
        "SELECT {CHILD_COLUMNS} FROM task_children WHERE state IN ('spawned', 'running') \
         ORDER BY created_at ASC, task_id ASC"
    );
    let mut statement = connection
        .prepare(&sql)
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([], child_from_row)
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row.map_err(|error| classify_sqlite(&error))?);
    }
    Ok(out)
}

/// Every row a previous owner could have left unfinished, with the run it describes.
///
/// `spawned`, `running` **and** `queued`: a queued child was accepted for a slot, and the process
/// that accepted it is gone, so nothing will ever admit it. Recovery has to close it — a row that
/// keeps saying `queued` is the durable record claiming work is still on its way.
pub fn unsettled_runs(connection: &Connection) -> Result<Vec<(TaskChildRow, u64)>, StoreError> {
    let sql = format!(
        "SELECT {CHILD_COLUMNS}, {RUN_GENERATION_COLUMN} FROM task_children \
         WHERE state IN ('spawned', 'queued', 'running') \
         ORDER BY created_at ASC, task_id ASC"
    );
    let mut statement = connection
        .prepare(&sql)
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([], |row| {
            // By name, not by position: `CHILD_COLUMNS` grows, and a hard-coded index here
            // silently read the wrong column the day two bounds columns were added.
            Ok((
                child_from_row(row)?,
                row.get::<_, i64>(RUN_GENERATION_COLUMN)?.max(0) as u64,
            ))
        })
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row.map_err(|error| classify_sqlite(&error))?);
    }
    Ok(out)
}

/// The run a task's row describes (`None` = no such row).
///
/// `0` is the compatibility reading: the row predates the generation column, so nothing on record
/// says which run it was. It is never back-filled.
pub fn generation_of(connection: &Connection, task_id: &str) -> Result<Option<u64>, StoreError> {
    match connection.query_row(
        "SELECT run_generation FROM task_children WHERE task_id = ?1",
        rusqlite::params![task_id],
        |row| row.get::<_, i64>(0),
    ) {
        Ok(value) => Ok(Some(value.max(0) as u64)),
        Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
        Err(error) => Err(classify_sqlite(&error)),
    }
}

/// Admits a new run of a **settled** child: one statement moves `settled` → `running` and the
/// generation forward, so the run a result belongs to cannot be two different numbers.
///
/// `expected_generation` is the generation the caller read from the row; a mismatch means someone
/// else moved it, and the answer is `None` — never "admitted anyway".
///
/// `None` is also the answer for a legacy row (`0`): its earlier outcome sits at revision 1 with
/// no generation to tell a second run apart from it, so admitting one would collide with that
/// revision and quietly lose the new run's result. Refusing is the honest answer.
pub fn begin_run(
    connection: &Connection,
    task_id: &str,
    expected_generation: u64,
    at: &str,
) -> Result<Option<u64>, StoreError> {
    if expected_generation == 0 {
        return Ok(None);
    }
    let next = expected_generation.saturating_add(1);
    let changed = connection
        .execute(
            "UPDATE task_children SET state = 'running', run_generation = ?3, updated_at = ?4 \
             WHERE task_id = ?1 AND state = 'settled' AND run_generation = ?2",
            rusqlite::params![task_id, expected_generation as i64, next as i64, at],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(if changed == 1 { Some(next) } else { None })
}

/// Admits a new run of a **settled** child into the **queue**: `settled` → `queued` and the
/// generation forward, one guarded statement.
///
/// A resume that has to wait for a slot is still a new run, and it has to own its generation
/// *before* it waits. Otherwise a cancellation before admission settles the previous run's
/// number: the row is still `settled` at `N`, the guarded settlement for `N` matches nothing,
/// and the child is left looking queued for ever. Admission later only moves `queued` →
/// `running` at the generation this statement wrote.
///
/// `None` = nothing was admitted (the row is not `settled` at `expected_generation`, or it is
/// a legacy row at generation `0`). The caller refuses the resume and leaves the record alone.
pub fn begin_run_queued(
    connection: &Connection,
    task_id: &str,
    expected_generation: u64,
    at: &str,
) -> Result<Option<u64>, StoreError> {
    if expected_generation == 0 {
        return Ok(None);
    }
    let next = expected_generation.saturating_add(1);
    let changed = connection
        .execute(
            "UPDATE task_children SET state = 'queued', run_generation = ?3, updated_at = ?4 \
             WHERE task_id = ?1 AND state = 'settled' AND run_generation = ?2",
            rusqlite::params![task_id, expected_generation as i64, next as i64, at],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(if changed == 1 { Some(next) } else { None })
}

/// What [`settle_run`] did.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SettleOutcome {
    /// The row moved to its terminal state **and** its result is in the store.
    Written,
    /// The row was not in the state and generation the caller proved, so nothing was written.
    ///
    /// A caller that hears this must not report the child as settled: the row it was describing
    /// is somebody else's now.
    Conflict,
}

/// Settles one run: the terminal state and its result land in **one** transaction, guarded by the
/// run generation.
///
/// Two facts that must never disagree — "the child is settled" and "here is its outcome" — are
/// one write. The guard is the generation: a late settlement of run N cannot close run N+1, and a
/// settlement whose revision already exists is a real conflict, not a duplicate delivery, so the
/// result is a plain `INSERT` whose failure takes the whole thing back. The state is therefore
/// never moved on its own.
pub fn settle_run(
    connection: &Connection,
    task_id: &str,
    generation: u64,
    state: &str,
    result: &TaskResultRow,
    at: &str,
) -> Result<SettleOutcome, StoreError> {
    connection
        .execute_batch("BEGIN IMMEDIATE")
        .map_err(|error| classify_sqlite(&error))?;
    let moved = connection.execute(
        "UPDATE task_children SET state = ?3, updated_at = ?4 \
         WHERE task_id = ?1 AND run_generation = ?2 AND state IN ('spawned', 'queued', 'running')",
        rusqlite::params![task_id, generation as i64, state, at],
    );
    match moved {
        Ok(1) => {}
        Ok(_) => {
            let _ = connection.execute_batch("ROLLBACK");
            return Ok(SettleOutcome::Conflict);
        }
        Err(error) => {
            let _ = connection.execute_batch("ROLLBACK");
            return Err(classify_sqlite(&error));
        }
    }
    let inserted = connection.execute(
        "INSERT INTO task_results \
         (task_id, parent_turn_id, result_revision, kind, summary, result_ref, \
          artifact_refs, verification_state, base_digest, changed_paths, requests_used, \
          recorded_at, consumed_at) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, NULL)",
        rusqlite::params![
            result.task_id,
            result.parent_turn_id,
            result.result_revision as i64,
            result.kind,
            result.summary,
            result.result_ref,
            result.artifact_refs,
            result.verification_state,
            result.base_digest,
            result.changed_paths,
            result.requests_used as i64,
            result.recorded_at,
        ],
    );
    match inserted {
        Ok(1) => {
            connection
                .execute_batch("COMMIT")
                .map_err(|error| classify_sqlite(&error))?;
            Ok(SettleOutcome::Written)
        }
        Ok(other) => {
            let _ = connection.execute_batch("ROLLBACK");
            Err(StoreError::IllegalState(format!(
                "{task_id}: the settlement of run {generation} wrote {other} result rows; nothing \
                 was committed"
            )))
        }
        Err(error) => {
            let _ = connection.execute_batch("ROLLBACK");
            Err(classify_sqlite(&error))
        }
    }
}

/// Moves a run to a terminal state that already has its result (no new row is written).
///
/// This is the "a kill landed between the result write and the state write" case: the result is
/// the stronger fact, so recovery keeps it and only corrects the state — under the same generation
/// guard, so it cannot close a run it did not read. `false` = the row was not in that run and that
/// live state any more, which the caller reports as "skipped", never as "settled".
pub fn retire_run(
    connection: &Connection,
    task_id: &str,
    generation: u64,
    state: &str,
    at: &str,
) -> Result<bool, StoreError> {
    let changed = connection
        .execute(
            "UPDATE task_children SET state = ?3, updated_at = ?4 \
             WHERE task_id = ?1 AND run_generation = ?2 \
               AND state IN ('spawned', 'queued', 'running')",
            rusqlite::params![task_id, generation as i64, state, at],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(changed == 1)
}

pub fn results_of(
    connection: &Connection,
    parent_turn_id: &str,
) -> Result<Vec<TaskResultRow>, StoreError> {
    let sql = format!(
        "SELECT {RESULT_COLUMNS} FROM task_results WHERE parent_turn_id = ?1 \
         ORDER BY result_revision ASC, task_id ASC"
    );
    let mut statement = connection
        .prepare(&sql)
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(rusqlite::params![parent_turn_id], result_from_row)
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row.map_err(|error| classify_sqlite(&error))?);
    }
    Ok(out)
}

/// Results of one parent that have not entered its context yet (§16.3 T2).
///
/// What `consumed_at` says is irrelevant here: a result already merged into the workspace
/// can still be one the model has never read, and that is exactly the case this fold
/// exists to fix.
pub fn unaccepted_of(
    connection: &Connection,
    parent_turn_id: &str,
) -> Result<Vec<TaskResultRow>, StoreError> {
    let sql = format!(
        "SELECT {RESULT_COLUMNS} FROM task_results WHERE parent_turn_id = ?1 \
         AND {CONTEXT_ACCEPTED_COLUMN} IS NULL \
         ORDER BY result_revision ASC, task_id ASC"
    );
    let mut statement = connection
        .prepare(&sql)
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(rusqlite::params![parent_turn_id], result_from_row)
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row.map_err(|error| classify_sqlite(&error))?);
    }
    Ok(out)
}

/// The results a **parent session/branch** has not shown its model yet (F3B C2).
///
/// This is the cross-turn read §14.2 asks for: a detached child's result is written under the
/// turn that spawned it, and the turn that first reads it is usually a *later* one. Scoping by
/// `(session, branch)` — never by turn — is what makes it reachable at all, and the join through
/// `turns` is what keeps another conversation's results out: each result belongs to the turn
/// that recorded it, and that turn carries the session and the branch.
pub fn unaccepted_in_scope(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
) -> Result<Vec<TaskResultRow>, StoreError> {
    // The column list is qualified: `parent_turn_id` exists on the joined `turns` table too,
    // and an unqualified name would be ambiguous. The scope itself comes from the turn that
    // recorded the result (`task_results.parent_turn_id` -> `turns`), which is where the
    // session and the branch of the conversation that owns it live.
    let sql = format!(
        "SELECT r.task_id, r.parent_turn_id, r.result_revision, r.kind, r.summary, \
                r.result_ref, r.artifact_refs, r.verification_state, r.base_digest, \
                r.changed_paths, r.requests_used, r.recorded_at, r.consumed_at, \
                r.merge_committed_at, r.merge_claim_at \
         FROM task_results r \
         JOIN turns t ON t.turn_id = r.parent_turn_id \
         WHERE t.session_id = ?1 AND t.branch_id = ?2 \
           AND r.{CONTEXT_ACCEPTED_COLUMN} IS NULL \
         ORDER BY r.recorded_at ASC, r.task_id ASC, r.result_revision ASC"
    );
    read_results(connection, &sql, session_id, branch_id)
}

/// The children of one parent session/branch, in creation order (F3B C2 coordinates).
///
/// Same scope rule as the results above, and for the same reason: a child spawned by an earlier
/// turn of this conversation is still this conversation's child.
pub fn children_in_scope(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
) -> Result<Vec<TaskChildRow>, StoreError> {
    // Derived from `CHILD_COLUMNS` so a new column cannot leave this query one field short of
    // `child_from_row` (that mismatch used to surface as "no coordinate block" upstream,
    // because the caller maps the read error to `None`).
    let columns = CHILD_COLUMNS
        .split(',')
        .map(|column| format!("c.{}", column.trim()))
        .collect::<Vec<_>>()
        .join(", ");
    let sql = format!(
        "SELECT {columns} \
         FROM task_children c \
         JOIN turns t ON t.turn_id = c.parent_turn_id \
         WHERE c.parent_session_id = ?1 AND t.branch_id = ?2 \
         ORDER BY c.created_at ASC, c.task_id ASC"
    );
    let mut statement = connection
        .prepare(&sql)
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(rusqlite::params![session_id, branch_id], child_from_row)
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row.map_err(|error| classify_sqlite(&error))?);
    }
    Ok(out)
}

/// Every result of a parent session/branch, oldest first (the goal's "new facts" input).
pub fn results_in_scope(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
) -> Result<Vec<TaskResultRow>, StoreError> {
    let sql = "SELECT r.task_id, r.parent_turn_id, r.result_revision, r.kind, r.summary, \
                      r.result_ref, r.artifact_refs, r.verification_state, r.base_digest, \
                      r.changed_paths, r.requests_used, r.recorded_at, r.consumed_at, \
                r.merge_committed_at, r.merge_claim_at \
               FROM task_results r \
               JOIN turns t ON t.turn_id = r.parent_turn_id \
               WHERE t.session_id = ?1 AND t.branch_id = ?2 \
               ORDER BY r.recorded_at ASC, r.task_id ASC, r.result_revision ASC";
    read_results(connection, sql, session_id, branch_id)
}

fn read_results(
    connection: &Connection,
    sql: &str,
    session_id: &str,
    branch_id: &str,
) -> Result<Vec<TaskResultRow>, StoreError> {
    let mut statement = connection
        .prepare(sql)
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(rusqlite::params![session_id, branch_id], result_from_row)
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row.map_err(|error| classify_sqlite(&error))?);
    }
    Ok(out)
}

/// Marks one result as carried by a request the parent model actually read.
///
/// Idempotent: the first acceptance owns the timestamp and a second call changes nothing.
/// Called only after an answered request, never at offer time — a request that failed
/// taught the model nothing, and the same result has to be offered again.
pub fn mark_context_accepted(
    connection: &Connection,
    task_id: &str,
    result_revision: u64,
    at: &str,
) -> Result<bool, StoreError> {
    let changed = connection
        .execute(
            "UPDATE task_results SET context_accepted_at = ?3 \
             WHERE task_id = ?1 AND result_revision = ?2 AND context_accepted_at IS NULL",
            rusqlite::params![task_id, result_revision as i64, at],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(changed == 1)
}

/// One result a merge commit is about: which task, which revision.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MergeEntry {
    pub task_id: String,
    pub result_revision: u64,
}

impl MergeEntry {
    pub fn new(task_id: impl Into<String>, result_revision: u64) -> MergeEntry {
        MergeEntry {
            task_id: task_id.into(),
            result_revision,
        }
    }
}

/// Runs `job` inside one `BEGIN IMMEDIATE` transaction: all of it lands, or none of it does.
///
/// A merge is a **batch act**: claiming three results one at a time leaves a half-claimed batch
/// when the third refuses, and no failure path can tell that apart from a deliberate claim. The
/// store is the only place that can make "all of them" true, so it is where the boundary lives.
fn in_one_transaction<T>(
    connection: &Connection,
    job: impl FnOnce(&Connection) -> Result<T, StoreError>,
) -> Result<T, StoreError> {
    connection
        .execute_batch("BEGIN IMMEDIATE")
        .map_err(|error| classify_sqlite(&error))?;
    match job(connection) {
        Ok(value) => {
            connection
                .execute_batch("COMMIT")
                .map_err(|error| classify_sqlite(&error))?;
            Ok(value)
        }
        Err(error) => {
            // The rollback is attempted, and its own failure is not allowed to replace the real
            // reason: the caller has to hear why the batch failed.
            let _ = connection.execute_batch("ROLLBACK");
            Err(error)
        }
    }
}

/// Claims the whole batch of results for one merge commit (F3B C3, transactional).
///
/// Every entry has to be claimable: a revision that does not exist, one that is **already
/// merged**, or a write that fails takes the whole batch back — a merge that half-claimed its
/// inputs is a state nobody can reason about afterwards.
///
/// A residual claim (`consumed_at` set, `merge_committed_at` NULL) is **adopted**: that is exactly
/// what a previous commit that failed after claiming and could not release leaves behind, and the
/// retry has to be able to take it over. Adopting it is not reporting success — the success
/// credential is written by [`commit_merge_results`] only.
pub fn claim_merge_results(
    connection: &Connection,
    entries: &[MergeEntry],
    at: &str,
) -> Result<(), StoreError> {
    if entries.is_empty() {
        return Err(StoreError::IllegalState(
            "a merge claims at least one result".to_string(),
        ));
    }
    in_one_transaction(connection, |connection| {
        for entry in entries {
            let (consumed, claim, merged): (Option<String>, Option<String>, Option<String>) =
                connection
                    .query_row(
                        "SELECT consumed_at, merge_claim_at, merge_committed_at FROM task_results \
                         WHERE task_id = ?1 AND result_revision = ?2",
                        rusqlite::params![entry.task_id, entry.result_revision as i64],
                        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
                    )
                    .map_err(|error| match error {
                        rusqlite::Error::QueryReturnedNoRows => StoreError::IllegalState(format!(
                            "{}: result revision {} is not in the store",
                            entry.task_id, entry.result_revision
                        )),
                        other => classify_sqlite(&other),
                    })?;
            if merged.is_some() {
                return Err(StoreError::IllegalState(format!(
                    "{}: result revision {} is already merged into the parent tree",
                    entry.task_id, entry.result_revision
                )));
            }
            if consumed.is_some() && claim.is_none() {
                // Legacy claim: a build before the generation column wrote `consumed_at` and
                // nothing else, and that may have been a completed merge. Refused, and the row is
                // left exactly as it was — no adoption, no new success credential.
                return Err(StoreError::IllegalState(format!(
                    "{}: result revision {} carries a claim from an older build whose outcome \
                     cannot be established; it is not adopted or merged again",
                    entry.task_id, entry.result_revision
                )));
            }
            if consumed.is_none() {
                let changed = connection
                    .execute(
                        "UPDATE task_results SET consumed_at = ?3, merge_claim_at = ?3 \
                         WHERE task_id = ?1 AND result_revision = ?2 AND consumed_at IS NULL",
                        rusqlite::params![entry.task_id, entry.result_revision as i64, at],
                    )
                    .map_err(|error| classify_sqlite(&error))?;
                if changed != 1 {
                    return Err(StoreError::IllegalState(format!(
                        "{}: the claim on result revision {} could not be taken",
                        entry.task_id, entry.result_revision
                    )));
                }
                continue;
            }
            // A **new** residual claim (this build's own, no success credential) is adopted:
            // same batch, same outcome — the retry of a commit that never recorded its success.
            let changed = connection
                .execute(
                    "UPDATE task_results SET merge_claim_at = ?3 \
                     WHERE task_id = ?1 AND result_revision = ?2 \
                       AND merge_committed_at IS NULL AND merge_claim_at IS NOT NULL",
                    rusqlite::params![entry.task_id, entry.result_revision as i64, at],
                )
                .map_err(|error| classify_sqlite(&error))?;
            if changed != 1 {
                return Err(StoreError::IllegalState(format!(
                    "{}: the residual claim on result revision {} could not be adopted",
                    entry.task_id, entry.result_revision
                )));
            }
        }
        Ok(())
    })
}

/// Records the batch as **merged** — the durable success credential (F3B C3).
///
/// Called only after every file is in place and the whole batch is claimed. One transaction, so a
/// refusal on the second entry cannot leave the first one looking merged.
pub fn commit_merge_results(
    connection: &Connection,
    entries: &[MergeEntry],
    at: &str,
) -> Result<(), StoreError> {
    if entries.is_empty() {
        return Err(StoreError::IllegalState(
            "a merge commits at least one result".to_string(),
        ));
    }
    in_one_transaction(connection, |connection| {
        for entry in entries {
            let changed = connection
                .execute(
                    "UPDATE task_results SET merge_committed_at = ?3 \
                     WHERE task_id = ?1 AND result_revision = ?2 \
                       AND consumed_at IS NOT NULL AND merge_claim_at IS NOT NULL \
                       AND merge_committed_at IS NULL",
                    rusqlite::params![entry.task_id, entry.result_revision as i64, at],
                )
                .map_err(|error| classify_sqlite(&error))?;
            if changed != 1 {
                return Err(StoreError::IllegalState(format!(
                    "{}: result revision {} could not be recorded as merged (it is not claimed, \
                     or it already is)",
                    entry.task_id, entry.result_revision
                )));
            }
        }
        Ok(())
    })
}

/// Gives a **failed** batch back: its claims, and any non-success residue on those entries.
///
/// `merge_committed_at IS NULL` in the `WHERE` clause is the whole point: a result that really was
/// merged is never un-claimed by a later failure of some other batch. What this clears is the
/// claim (and nothing else) of entries the failure left behind.
pub fn release_merge_results(
    connection: &Connection,
    entries: &[MergeEntry],
) -> Result<(), StoreError> {
    if entries.is_empty() {
        return Ok(());
    }
    in_one_transaction(connection, |connection| {
        for entry in entries {
            connection
                .execute(
                    "UPDATE task_results SET consumed_at = NULL, merge_claim_at = NULL \
                     WHERE task_id = ?1 AND result_revision = ?2 \
                       AND merge_committed_at IS NULL AND merge_claim_at IS NOT NULL",
                    rusqlite::params![entry.task_id, entry.result_revision as i64],
                )
                .map_err(|error| classify_sqlite(&error))?;
        }
        Ok(())
    })
}

/// The consumed receipts of one parent, as `(taskId, resultRevision)`.
pub fn consumed_of(
    connection: &Connection,
    parent_turn_id: &str,
) -> Result<Vec<(String, u64)>, StoreError> {
    let mut statement = connection
        .prepare(
            "SELECT task_id, result_revision FROM task_results \
             WHERE parent_turn_id = ?1 AND consumed_at IS NOT NULL \
             ORDER BY result_revision ASC, task_id ASC",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(rusqlite::params![parent_turn_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, i64>(1)?.max(0) as u64,
            ))
        })
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row.map_err(|error| classify_sqlite(&error))?);
    }
    Ok(out)
}
