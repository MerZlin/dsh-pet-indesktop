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

use std::collections::{BTreeMap, BTreeSet};

use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::ids::Identity;
use rusqlite::{Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::error::{classify_sqlite, StoreError};
use crate::{NewEvent, Store};

/// The branch-lane kind recording one parent-visible child result.
pub const TASK_RESULT_EVENT_KIND: &str = "task_result";
/// The branch-lane kind recording that a parent model read one result.
pub const TASK_RESULT_ACCEPTED_EVENT_KIND: &str = "task_result_accepted";
/// Both kinds, in the narrow branch-lane read.
pub const TASK_RESULT_EVENT_KINDS: &[&str] =
    &[TASK_RESULT_EVENT_KIND, TASK_RESULT_ACCEPTED_EVENT_KIND];

/// The replayable receipt consumption fact written with a served model reply.
pub const ASYNC_CONSUMED_EVENT_KIND: &str = pet_kernel::event::ASYNC_CONSUMED_EVENT_KIND;

/// The kinds an unaccepted-result read needs: results, the legacy acceptance index, and the
/// consumption facts that stay authoritative when that index was never updated.
pub const TASK_RESULT_READ_EVENT_KINDS: &[&str] = &[
    TASK_RESULT_EVENT_KIND,
    TASK_RESULT_ACCEPTED_EVENT_KIND,
    ASYNC_CONSUMED_EVENT_KIND,
];

/// One result's receipt identity, exactly as the next-request projection spells it.
pub fn result_receipt(task_id: &str, result_revision: u64) -> String {
    format!("{task_id}@{result_revision}")
}

/// Every receipt identity a branch lineage records as consumed by a served reply.
pub fn consumed_receipts(events: &[EventEnvelope]) -> BTreeSet<String> {
    events
        .iter()
        .filter_map(|event| {
            if event.category != Category::Branch
                || event.payload.get("kind").and_then(Value::as_str)
                    != Some(ASYNC_CONSUMED_EVENT_KIND)
            {
                return None;
            }
            event
                .payload
                .get("receipt")
                .and_then(Value::as_str)
                .map(str::to_string)
        })
        .collect()
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct EvaluatorBinding {
    pub task_id: String,
    pub parent_turn_id: String,
    pub goal_id: String,
    pub goal_revision: u64,
    pub criterion_revision: u64,
    pub workspace_digest: String,
    pub artifact_refs: Vec<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct EvaluatorSettlement {
    pub task_id: String,
    pub parent_turn_id: String,
    pub goal_id: String,
    pub goal_revision: u64,
    pub criterion_revision: u64,
    pub workspace_digest: String,
    pub artifact_refs: Vec<String>,
    pub verdict: String,
    pub evidence_ref: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum EvaluatorSettleOutcome {
    Written,
    Duplicate,
    Mismatch,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct EvaluatorBindingRow {
    pub task_id: String,
    pub parent_turn_id: String,
    pub goal_id: String,
    pub goal_revision: u64,
    pub criterion_revision: u64,
    pub workspace_digest: String,
    pub artifact_refs: Vec<String>,
    pub state: String,
    pub verdict: Option<String>,
    pub evidence_ref: Option<String>,
}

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
    -- How the child was started (`model_task_spawn` / `auto_reviewer` / `goals_evaluator`).
    -- Nullable on purpose: a row written before this column existed reads as unknown, never
    -- guessed from the task text or role.
    origin TEXT,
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
    -- The deterministic branch-lane event id once this result was eventized. NULL means a
    -- genuinely un-eventized legacy row; every eventized row is governed by visual lineage and
    -- must never resurrect through the legacy index fallback after its event is pruned or hidden.
    lane_event_id TEXT,
    PRIMARY KEY (task_id, result_revision)
);
CREATE INDEX IF NOT EXISTS task_results_parent ON task_results(parent_turn_id);
CREATE TABLE IF NOT EXISTS evaluator_bindings (
    task_id TEXT PRIMARY KEY,
    parent_turn_id TEXT NOT NULL,
    goal_id TEXT NOT NULL,
    goal_revision INTEGER NOT NULL,
    criterion_revision INTEGER NOT NULL,
    workspace_digest TEXT NOT NULL,
    artifact_refs TEXT NOT NULL,
    state TEXT NOT NULL,
    verdict TEXT,
    evidence_ref TEXT,
    created_at TEXT NOT NULL,
    settled_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS evaluator_binding_parent_goal
    ON evaluator_bindings(parent_turn_id, goal_id, goal_revision);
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
    // Which branch-lane event made this row replayable. Additive and guarded: a row that never
    // had an event stays NULL (the legacy compatibility row); rows written before this column
    // are back-filled from an existing `task_result` lane record.
    if !crate::rewind::has_column(connection, "task_results", "lane_event_id")? {
        connection
            .execute_batch("ALTER TABLE task_results ADD COLUMN lane_event_id TEXT")
            .map_err(|error| classify_sqlite(&error))?;
    }
    connection
        .execute(
            "UPDATE task_results SET lane_event_id = ( \
                 SELECT e.event_id FROM events e \
                 WHERE e.category = 'branch' \
                   AND json_extract(e.envelope, '$.payload.kind') = 'task_result' \
                   AND json_extract(e.envelope, '$.payload.taskId') = task_results.task_id \
                   AND CAST(json_extract(e.envelope, '$.payload.resultRevision') AS INTEGER) = task_results.result_revision \
                 ORDER BY e.row_id LIMIT 1) \
             WHERE lane_event_id IS NULL AND EXISTS ( \
                 SELECT 1 FROM events e \
                 WHERE e.category = 'branch' \
                   AND json_extract(e.envelope, '$.payload.kind') = 'task_result' \
                   AND json_extract(e.envelope, '$.payload.taskId') = task_results.task_id \
                   AND CAST(json_extract(e.envelope, '$.payload.resultRevision') AS INTEGER) = task_results.result_revision)",
            [],
        )
        .map_err(|error| classify_sqlite(&error))?;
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
    // Where the child came from (cost attribution). Nullable: a row written before this column
    // existed reads `NULL` = unknown, never back-filled from prompt text or today's roles.
    ("origin", "TEXT"),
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
    /// How this child was started (`model_task_spawn` / `auto_reviewer` / `goals_evaluator`).
    /// `None` = row written before the column existed: readers report unknown and never guess.
    pub origin: Option<String>,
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
     exec_snapshot, detached, wall_clock_ms, tool_time_ms, origin";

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

/// The projected state of a settled child whose result lane is durable but not published yet.
///
/// The settlement transaction commits the terminal row, the result index row and the lane event
/// together; publication is a separate step. Between the two, a reader that judged the child by
/// the row alone would call it finished with no visible result to hand out. Wait, join and close
/// treat it as still owing its result instead of idle or closed.
pub const PENDING_PUBLICATION_STATE: &str = "pending_publication";

fn pending_publication_state(alias: &str) -> String {
    format!(
        "CASE WHEN {alias}.state NOT IN ('spawned', 'queued', 'running') AND EXISTS (\
             SELECT 1 FROM task_results r JOIN events e ON e.event_id = r.lane_event_id \
             WHERE r.task_id = {alias}.task_id AND r.lane_event_id IS NOT NULL \
               AND e.published_at IS NULL \
               AND r.result_revision = CASE WHEN {alias}.run_generation < 1 THEN 1 ELSE {alias}.run_generation END\
         ) THEN '{PENDING_PUBLICATION_STATE}' ELSE {alias}.state END"
    )
}

fn child_columns_with_state(alias: &str) -> String {
    CHILD_COLUMNS
        .split(',')
        .map(|column| {
            let column = column.trim();
            if column == "state" {
                format!("{} AS state", pending_publication_state(alias))
            } else {
                format!("{alias}.{column}")
            }
        })
        .collect::<Vec<_>>()
        .join(", ")
}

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
        origin: row.get(25)?,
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
pub fn record_evaluator_spawn(
    connection: &Connection,
    row: &TaskChildRow,
    binding: &EvaluatorBinding,
) -> Result<bool, StoreError> {
    if row.task_id != binding.task_id
        || row.parent_turn_id != binding.parent_turn_id
        || row.workspace_mode != "read_only"
        || row.role_id.as_deref() != Some("reviewer")
    {
        return Err(StoreError::IllegalState(
            "evaluator child spawn metadata mismatch".into(),
        ));
    }
    let tx = connection
        .unchecked_transaction()
        .map_err(|error| classify_sqlite(&error))?;
    let inserted = record_spawn(&tx, row)?;
    if inserted {
        record_evaluator_binding(&tx, binding)?;
    }
    tx.commit().map_err(|error| classify_sqlite(&error))?;
    Ok(inserted)
}

/// Refuses a review that never got a child: the binding is inserted and settled as `unknown`
/// in **one** transaction.
///
/// Two writes used to be two commits, and a process that died — or a second step that failed —
/// between them left a `pending` binding with no child row at all. Nothing in a restart ever
/// named such a row (the child reconcile pass only knows child rows), so it stayed pending
/// forever and a late `DONE` carrying the same tuple was still accepted. One commit removes
/// that state: either both facts are durable, or neither is.
pub fn settle_unknown_evaluator(
    connection: &Connection,
    binding: &EvaluatorBinding,
    evidence_ref: &str,
) -> Result<EvaluatorSettleOutcome, StoreError> {
    let tx = connection
        .unchecked_transaction()
        .map_err(|error| classify_sqlite(&error))?;
    record_evaluator_binding(&tx, binding)?;
    let settlement = EvaluatorSettlement {
        task_id: binding.task_id.clone(),
        parent_turn_id: binding.parent_turn_id.clone(),
        goal_id: binding.goal_id.clone(),
        goal_revision: binding.goal_revision,
        criterion_revision: binding.criterion_revision,
        workspace_digest: binding.workspace_digest.clone(),
        artifact_refs: binding.artifact_refs.clone(),
        verdict: "unknown".into(),
        evidence_ref: evidence_ref.to_string(),
    };
    let outcome = settle_evaluator_in(&tx, &settlement)?;
    tx.commit().map_err(|error| classify_sqlite(&error))?;
    Ok(outcome)
}

/// The columns `record_evaluator_binding` compares before it writes, as the row reads them.
type ExistingBinding = (String, String, i64, i64, String, String, String, String);

/// The columns `settle_evaluator` compares, including the state it may settle from.
type BindingToSettle = (
    String,
    String,
    i64,
    i64,
    String,
    String,
    String,
    Option<String>,
    Option<String>,
);

pub fn record_evaluator_binding(
    connection: &Connection,
    binding: &EvaluatorBinding,
) -> Result<(), StoreError> {
    let encoded_refs = serde_json::to_string(&binding.artifact_refs)
        .map_err(|_| StoreError::IllegalState("evaluator artifact refs".into()))?;
    let existing: Option<ExistingBinding> = connection
        .query_row(
            "SELECT parent_turn_id, goal_id, goal_revision, criterion_revision, workspace_digest, artifact_refs, state, task_id FROM evaluator_bindings WHERE task_id = ?1",
            [&binding.task_id],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?, row.get(5)?, row.get(6)?, row.get(7)?)),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some((
        parent_turn_id,
        goal_id,
        goal_revision,
        criterion_revision,
        digest,
        refs,
        _,
        task_id,
    )) = existing
    {
        let goal_revision = u64::try_from(goal_revision).unwrap_or(0);
        let criterion_revision = u64::try_from(criterion_revision).unwrap_or(0);
        return if task_id == binding.task_id
            && parent_turn_id == binding.parent_turn_id
            && goal_id == binding.goal_id
            && goal_revision == binding.goal_revision
            && criterion_revision == binding.criterion_revision
            && digest == binding.workspace_digest
            && refs == encoded_refs
        {
            Ok(())
        } else {
            Err(StoreError::IllegalState(
                "evaluator task binding conflict".into(),
            ))
        };
    }
    connection.execute(
        "INSERT INTO evaluator_bindings (task_id,parent_turn_id,goal_id,goal_revision,criterion_revision,workspace_digest,artifact_refs,state,created_at) VALUES (?1,?2,?3,?4,?5,?6,?7,'pending',strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        rusqlite::params![binding.task_id, binding.parent_turn_id, binding.goal_id, binding.goal_revision, binding.criterion_revision, binding.workspace_digest, encoded_refs],
    ).map_err(|error| classify_sqlite(&error))?;
    Ok(())
}

pub fn settle_evaluator(
    connection: &Connection,
    settlement: &EvaluatorSettlement,
) -> Result<EvaluatorSettleOutcome, StoreError> {
    let tx = connection
        .unchecked_transaction()
        .map_err(|error| classify_sqlite(&error))?;
    let outcome = settle_evaluator_in(&tx, settlement)?;
    tx.commit().map_err(|error| classify_sqlite(&error))?;
    Ok(outcome)
}

/// The settle itself, inside the caller's transaction.
///
/// Split out because both callers own a transaction and it has to be the same one: a plain
/// verdict, and a refusal that inserts its own binding and settles it in a single commit.
fn settle_evaluator_in(
    connection: &Connection,
    settlement: &EvaluatorSettlement,
) -> Result<EvaluatorSettleOutcome, StoreError> {
    let refs = serde_json::to_string(&settlement.artifact_refs)
        .map_err(|_| StoreError::IllegalState("evaluator artifact refs".into()))?;
    let row: Option<BindingToSettle> = connection.query_row(
        "SELECT parent_turn_id,goal_id,goal_revision,criterion_revision,workspace_digest,artifact_refs,state,verdict,evidence_ref FROM evaluator_bindings WHERE task_id=?1",
        [&settlement.task_id],
        |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?,row.get(4)?,row.get(5)?,row.get(6)?,row.get(7)?,row.get(8)?)),
    ).optional().map_err(|error| classify_sqlite(&error))?;
    let Some((
        parent_turn,
        goal,
        revision,
        criterion_revision,
        digest,
        artifact_refs,
        state,
        verdict,
        evidence_ref,
    )) = row
    else {
        return Ok(EvaluatorSettleOutcome::Mismatch);
    };
    let matches = parent_turn == settlement.parent_turn_id
        && goal == settlement.goal_id
        && u64::try_from(revision).ok() == Some(settlement.goal_revision)
        && u64::try_from(criterion_revision).ok() == Some(settlement.criterion_revision)
        && digest == settlement.workspace_digest
        && artifact_refs == refs;
    if !matches {
        return Ok(EvaluatorSettleOutcome::Mismatch);
    }
    if state == "settled" {
        return Ok(
            if verdict.as_deref() == Some(&settlement.verdict)
                && evidence_ref.as_deref() == Some(&settlement.evidence_ref)
            {
                EvaluatorSettleOutcome::Duplicate
            } else {
                EvaluatorSettleOutcome::Mismatch
            },
        );
    }
    if state != "pending"
        || !matches!(
            settlement.verdict.as_str(),
            "done" | "continue" | "blocked" | "unknown"
        )
        || settlement.evidence_ref.trim().is_empty()
    {
        return Ok(EvaluatorSettleOutcome::Mismatch);
    }
    connection.execute(
        "UPDATE evaluator_bindings SET state='settled',verdict=?2,evidence_ref=?3,settled_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE task_id=?1 AND state='pending'",
        rusqlite::params![settlement.task_id, settlement.verdict, settlement.evidence_ref],
    ).map_err(|error| classify_sqlite(&error))?;
    Ok(EvaluatorSettleOutcome::Written)
}

pub fn evaluator_binding_for(
    connection: &Connection,
    parent_turn_id: &str,
    goal_id: &str,
    goal_revision: u64,
    criterion_revision: u64,
    workspace_digest: &str,
    artifact_refs: &[String],
) -> Result<Option<EvaluatorBindingRow>, StoreError> {
    let rows = evaluator_bindings(connection, parent_turn_id)?;
    Ok(rows.into_iter().find(|row| {
        row.goal_id == goal_id
            && row.goal_revision == goal_revision
            && row.criterion_revision == criterion_revision
            && row.workspace_digest == workspace_digest
            && row.artifact_refs == artifact_refs
    }))
}

pub fn evaluator_bindings(
    connection: &Connection,
    parent_turn_id: &str,
) -> Result<Vec<EvaluatorBindingRow>, StoreError> {
    let mut statement = connection.prepare(
        "SELECT task_id,parent_turn_id,goal_id,goal_revision,criterion_revision,workspace_digest,artifact_refs,state,verdict,evidence_ref FROM evaluator_bindings WHERE parent_turn_id=?1 ORDER BY created_at,task_id",
    ).map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map([parent_turn_id], |row| {
            let encoded: String = row.get(6)?;
            let artifact_refs = serde_json::from_str(&encoded).unwrap_or_default();
            Ok(EvaluatorBindingRow {
                task_id: row.get(0)?,
                parent_turn_id: row.get(1)?,
                goal_id: row.get(2)?,
                goal_revision: u64::try_from(row.get::<_, i64>(3)?).unwrap_or(0),
                criterion_revision: u64::try_from(row.get::<_, i64>(4)?).unwrap_or(0),
                workspace_digest: row.get(5)?,
                artifact_refs,
                state: row.get(7)?,
                verdict: row.get(8)?,
                evidence_ref: row.get(9)?,
            })
        })
        .map_err(|error| classify_sqlite(&error))?;
    rows.collect::<Result<Vec<_>, _>>()
        .map_err(|error| classify_sqlite(&error))
}

/// Retires the pending bindings of exactly the given tasks.
///
/// This is the primitive; [`retire_pending_evaluators`] is what startup recovery calls. A
/// settled row is untouched, and a retired row refuses a later verdict (see
/// `settle_evaluator`), so retiring is a one-way fact rather than a state a late answer can
/// walk back.
pub fn retire_unsettled_evaluators(
    connection: &Connection,
    task_ids: &[String],
    at: &str,
) -> Result<usize, StoreError> {
    let mut retired = 0;
    // A page of ids per statement keeps well under SQLite's bound-variable limit; recovery
    // passes a handful, and a whole-store pass is not this function's job.
    for page in task_ids.chunks(400) {
        let mut statement = connection
            .prepare(
                "UPDATE evaluator_bindings SET state='unknown',verdict='unknown',settled_at=?1 \
                 WHERE state='pending' AND task_id=?2",
            )
            .map_err(|error| classify_sqlite(&error))?;
        for task_id in page {
            retired += statement
                .execute(rusqlite::params![at, task_id])
                .map_err(|error| classify_sqlite(&error))?;
        }
    }
    Ok(retired)
}

/// Retires every pending binding that has no live owner.
///
/// Enumerating the bindings themselves — rather than the child rows a reconcile pass settled —
/// is what covers the shapes that pass cannot name: a child that settled its own result before
/// the binding was written, a child a previous open retired while that open died before it
/// could retire the binding, and a binding whose child row never existed at all.
///
/// The caller must hold the store's single-writer lease: "pending with nothing live in this
/// process" is only evidence about a dead writer when no other process can hold the store. A
/// second harness or `doctor` is refused at `Store::open` before it can reach this call, so
/// `keep_task_ids` is for rows this process is genuinely running (and for the rows a reconcile
/// pass skipped because the store's liveness registry named them).
pub fn retire_pending_evaluators(
    connection: &Connection,
    keep_task_ids: &[String],
    at: &str,
) -> Result<usize, StoreError> {
    let candidates: Vec<String> = {
        let mut statement = connection
            .prepare(
                "SELECT task_id FROM evaluator_bindings WHERE state='pending' ORDER BY task_id",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map([], |row| row.get::<_, String>(0))
            .map_err(|error| classify_sqlite(&error))?;
        let mut candidates = Vec::new();
        for row in rows {
            let task_id = row.map_err(|error| classify_sqlite(&error))?;
            if !keep_task_ids.iter().any(|keep| keep == &task_id) {
                candidates.push(task_id);
            }
        }
        candidates
    };
    retire_unsettled_evaluators(connection, &candidates, at)
}

pub fn record_spawn(connection: &Connection, row: &TaskChildRow) -> Result<bool, StoreError> {
    let inserted = connection
        .execute(
            "INSERT OR IGNORE INTO task_children \
             (task_id, parent_turn_id, parent_session_id, child_session_id, workspace_mode, \
              allowed_paths, reserved_requests, state, created_at, updated_at, role_id, \
              role_name, role_kind, role_model_connection_id, role_model_id, \n              model_provider, model_connection_id, model_id, \
              model_protocol, config_revision, brief, exec_snapshot, detached, \
              wall_clock_ms, tool_time_ms, origin, run_generation) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, \
                     ?16, ?17, ?18, ?19, ?20, ?21, ?22, ?23, ?24, ?25, ?26, ?27)",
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
                row.origin,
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
///
/// The row and the parent branch's ordered result fact land in one transaction: the row is
/// only the query index once a branch-lane event can replay the same result through fork cuts.
pub fn record_result(connection: &Connection, row: &TaskResultRow) -> Result<bool, StoreError> {
    record_result_with_lane(connection, row).map(|(inserted, _)| inserted)
}

pub(crate) fn record_result_with_lane(
    connection: &Connection,
    row: &TaskResultRow,
) -> Result<(bool, Option<LaneWrite>), StoreError> {
    connection
        .execute_batch("BEGIN IMMEDIATE")
        .map_err(|error| classify_sqlite(&error))?;
    let inserted = connection.execute(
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
    );
    match inserted {
        Ok(1) => match record_result_lane_event(connection, row) {
            Ok(lane) => {
                if let Some(lane) = &lane {
                    if let Err(error) = mark_result_eventized(
                        connection,
                        &row.task_id,
                        row.result_revision,
                        &lane.event_id,
                    ) {
                        let _ = connection.execute_batch("ROLLBACK");
                        return Err(error);
                    }
                }
                if let Err(error) = connection.execute_batch("COMMIT") {
                    let _ = connection.execute_batch("ROLLBACK");
                    return Err(classify_sqlite(&error));
                }
                Ok((true, lane))
            }
            Err(error) => {
                let _ = connection.execute_batch("ROLLBACK");
                Err(error)
            }
        },
        Ok(_) => {
            let _ = connection.execute_batch("ROLLBACK");
            Ok((false, None))
        }
        Err(error) => {
            let _ = connection.execute_batch("ROLLBACK");
            Err(classify_sqlite(&error))
        }
    }
}

fn mark_result_eventized(
    connection: &Connection,
    task_id: &str,
    result_revision: u64,
    event_id: &str,
) -> Result<(), StoreError> {
    connection
        .execute(
            "UPDATE task_results SET lane_event_id = ?3 WHERE task_id = ?1 AND result_revision = ?2",
            rusqlite::params![task_id, result_revision as i64, event_id],
        )
        .map_err(|error| classify_sqlite(&error))?;
    Ok(())
}

fn text_or_null(value: &str) -> Value {
    if value.is_empty() {
        Value::Null
    } else {
        Value::String(value.to_string())
    }
}

pub(crate) fn turn_route(
    connection: &Connection,
    parent_turn_id: &str,
) -> Result<Option<(String, String)>, StoreError> {
    connection
        .query_row(
            "SELECT session_id, branch_id FROM turns WHERE turn_id = ?1",
            rusqlite::params![parent_turn_id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))
}

fn task_origin(connection: &Connection, task_id: &str) -> Result<Option<String>, StoreError> {
    connection
        .query_row(
            "SELECT origin FROM task_children WHERE task_id = ?1",
            rusqlite::params![task_id],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))
        .map(Option::flatten)
}

/// The lane kinds whose branch facts need the target branch's history-domain backend.
const LANE_EVENT_KINDS: &[&str] = &[
    "task_result",
    "task_result_accepted",
    "task_guidance",
    "task_guidance_accepted",
    "task_response",
    "task_response_accepted",
    "background_started",
    "background_ended",
    "background_output_finalized",
    "background_accepted",
    "async_consumed",
];

/// The Harness backend used only when no durable route record exists at all.
const DEFAULT_HARNESS_BACKEND: &str = "backend:local-harness";

/// The backend constant older builds wrote lane facts under when they fell outside the
/// session's real history domain.
///
/// This is the whole compatibility set for lane-fact clearing: an old build wrote *lane* facts
/// (results, guidance, responses, exec markers, async consumption) under this constant while the
/// session's real history — its user intents and turn history — was already written under the
/// real domain. Only this exact constant is a provable legacy residue.
const LEGACY_LANE_BACKEND: &str = "backend:harness";

/// The child runner's history domain. A child session is persisted in `task_children`.
const CHILD_BACKEND: &str = "backend:child";

const HARNESS_BACKEND_META_KEY: &str = "harness_backend_id";

/// Test-only seam immediately before the clear transaction commits.
pub const HISTORY_CLEAR_BEFORE_COMMIT_SEAM: &str = "store.history_invalidate.before_commit";

fn non_empty_backend(value: Option<String>) -> Option<String> {
    value.filter(|backend| !backend.trim().is_empty())
}

fn lane_kind_list() -> String {
    LANE_EVENT_KINDS
        .iter()
        .map(|kind| format!("'{kind}'"))
        .collect::<Vec<_>>()
        .join(",")
}

/// The backend of the history domain a target branch belongs to, read from durable route
/// records (accepted submissions, real branch events, parent/child route, or the Harness
/// backend recorded when the store was opened).
///
/// Clear boundaries are keyed by `(session, profile, backend)`, so a lane fact must name
/// the target branch's domain, never the writer's constant.
pub fn branch_history_backend(
    connection: &Connection,
    profile_id: &str,
    session_id: &str,
    branch_id: &str,
) -> Result<String, StoreError> {
    let exact_acceptance = connection
        .query_row(
            "SELECT backend_id FROM acceptances \
             WHERE profile_id = ?1 AND session_id = ?2 AND branch_id = ?3 \
             ORDER BY accepted_sequence DESC LIMIT 1",
            rusqlite::params![profile_id, session_id, branch_id],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some(backend) = non_empty_backend(exact_acceptance.flatten()) {
        return Ok(backend);
    }

    let session_acceptance = connection
        .query_row(
            "SELECT backend_id FROM acceptances \
             WHERE profile_id = ?1 AND session_id = ?2 \
             ORDER BY accepted_sequence DESC LIMIT 1",
            rusqlite::params![profile_id, session_id],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some(backend) = non_empty_backend(session_acceptance.flatten()) {
        return Ok(backend);
    }

    let non_lane_sql = format!(
        "SELECT json_extract(envelope, '$.identity.backendId') FROM events \
         WHERE session_id = ?1 AND branch_id = ?2 \
           AND json_extract(envelope, '$.identity.profileId') = ?3 \
           AND COALESCE(json_extract(envelope, '$.payload.kind'), '') NOT IN ({}) \
         ORDER BY row_id DESC LIMIT 1",
        lane_kind_list()
    );
    let exact_event = connection
        .query_row(
            &non_lane_sql,
            rusqlite::params![session_id, branch_id, profile_id],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some(backend) = non_empty_backend(exact_event.flatten()) {
        return Ok(backend);
    }

    let session_non_lane_sql = format!(
        "SELECT json_extract(envelope, '$.identity.backendId') FROM events \
         WHERE session_id = ?1 \
           AND json_extract(envelope, '$.identity.profileId') = ?2 \
           AND COALESCE(json_extract(envelope, '$.payload.kind'), '') NOT IN ({}) \
         ORDER BY row_id DESC LIMIT 1",
        lane_kind_list()
    );
    let session_event = connection
        .query_row(
            &session_non_lane_sql,
            rusqlite::params![session_id, profile_id],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some(backend) = non_empty_backend(session_event.flatten()) {
        return Ok(backend);
    }

    let is_child = connection
        .query_row(
            "SELECT 1 FROM task_children WHERE child_session_id = ?1 LIMIT 1",
            rusqlite::params![session_id],
            |_| Ok(()),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?
        .is_some();
    if is_child {
        return Ok(CHILD_BACKEND.to_string());
    }

    let stored_harness = connection
        .query_row(
            "SELECT value FROM meta WHERE key = ?1",
            rusqlite::params![HARNESS_BACKEND_META_KEY],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some(backend) = non_empty_backend(stored_harness.flatten()) {
        return Ok(backend);
    }

    let exact_any = connection
        .query_row(
            "SELECT json_extract(envelope, '$.identity.backendId') FROM events \
             WHERE session_id = ?1 AND branch_id = ?2 \
               AND json_extract(envelope, '$.identity.profileId') = ?3 \
             ORDER BY row_id DESC LIMIT 1",
            rusqlite::params![session_id, branch_id, profile_id],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some(backend) = non_empty_backend(exact_any.flatten()) {
        return Ok(backend);
    }

    let session_any = connection
        .query_row(
            "SELECT json_extract(envelope, '$.identity.backendId') FROM events \
             WHERE session_id = ?1 \
               AND json_extract(envelope, '$.identity.profileId') = ?2 \
             ORDER BY row_id DESC LIMIT 1",
            rusqlite::params![session_id, profile_id],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some(backend) = non_empty_backend(session_any.flatten()) {
        return Ok(backend);
    }

    Ok(DEFAULT_HARNESS_BACKEND.to_string())
}

/// The history-domain backend of a target branch, read through the store's reader.
pub fn branch_history_backend_of(
    store: &Store,
    session_id: &str,
    branch_id: &str,
) -> Result<String, StoreError> {
    let profile = store.profile_id().to_string();
    let reader = store.reader()?;
    branch_history_backend(&reader, &profile, session_id, branch_id)
}

/// Records the Harness backend this store belongs to so lane facts written before the
/// first turn can still name the target history domain.
pub fn remember_harness_backend(store: &Store, backend_id: &str) -> Result<(), StoreError> {
    let backend = backend_id.trim().to_string();
    if backend.is_empty() {
        return Ok(());
    }
    store.inner.writer.run(move |connection| {
        connection
            .execute(
                "INSERT INTO meta (key, value) VALUES (?1, ?2) \
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                rusqlite::params![HARNESS_BACKEND_META_KEY, backend],
            )
            .map_err(|error| classify_sqlite(&error))?;
        Ok(())
    })
}

/// The provable legacy lane domains of this session whose whole durable footprint is lane facts.
///
/// Older builds wrote *some* lane facts under [`LEGACY_LANE_BACKEND`], a backend that did not
/// match the session's real history domain. Only that constant is a provable legacy residue:
/// "every event this backend still holds is a lane kind" is *not* evidence on its own, because a
/// real second history domain looks exactly the same once retention has aged its ordinary history
/// (user intents, turn history) away and left only an unconsumed lane fact. Restricting the set to
/// the constant — and additionally refusing any backend that a durable acceptance or a surviving
/// non-lane event proves is a real domain — keeps the compatibility clear from swallowing a live
/// second domain that simply lost its older events to retention.
fn legacy_lane_domain_backends(
    connection: &Connection,
    session_id: &str,
    profile_id: &str,
) -> Result<Vec<String>, StoreError> {
    let kinds = lane_kind_list();
    let sql = format!(
        "SELECT DISTINCT json_extract(e.envelope, '$.identity.backendId') FROM events e \
         WHERE e.session_id = ?1 \
           AND json_extract(e.envelope, '$.identity.profileId') = ?2 \
           AND json_extract(e.envelope, '$.identity.backendId') = ?3 \
           AND COALESCE(json_extract(e.envelope, '$.payload.kind'), '') IN ({kinds}) \
           AND NOT EXISTS ( \
             SELECT 1 FROM events o \
             WHERE o.session_id = e.session_id \
               AND json_extract(o.envelope, '$.identity.profileId') = ?2 \
               AND json_extract(o.envelope, '$.identity.backendId') = \
                   json_extract(e.envelope, '$.identity.backendId') \
               AND COALESCE(json_extract(o.envelope, '$.payload.kind'), '') NOT IN ({kinds}) \
           ) \
           AND NOT EXISTS ( \
             SELECT 1 FROM acceptances a \
             WHERE a.session_id = e.session_id \
               AND a.profile_id = ?2 \
               AND a.backend_id = json_extract(e.envelope, '$.identity.backendId') \
           )"
    );
    let mut statement = connection
        .prepare(&sql)
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(
            rusqlite::params![session_id, profile_id, LEGACY_LANE_BACKEND],
            |row| row.get::<_, Option<String>>(0),
        )
        .map_err(|error| classify_sqlite(&error))?;
    let mut backends = Vec::new();
    for row in rows {
        if let Some(backend) = non_empty_backend(row.map_err(|error| classify_sqlite(&error))?) {
            backends.push(backend);
        }
    }
    backends.sort();
    backends.dedup();
    Ok(backends)
}

/// What one in-transaction compatibility boundary pass found and recorded.
#[derive(Default)]
pub(crate) struct LegacyLaneClear {
    pub(crate) backends: Vec<String>,
}

/// Records the `history_memory_invalidated` boundary for every provable legacy lane domain
/// in the caller's current transaction. Recording it here is what lets the main-domain
/// invalidation, cleanup, coordinates and compatibility boundaries commit as one unit.
pub(crate) fn record_legacy_lane_boundaries_in_tx(
    connection: &Connection,
    identity: &Identity,
    mode: &str,
) -> Result<LegacyLaneClear, StoreError> {
    let mut summary = LegacyLaneClear::default();
    for backend in
        legacy_lane_domain_backends(connection, &identity.session_id, &identity.profile_id)?
    {
        if backend == identity.backend_id {
            continue;
        }
        let through: i64 = connection
            .query_row(
                "SELECT COALESCE(MAX(row_id), 0) FROM events \
                 WHERE session_id = ?1 \
                   AND json_extract(envelope, '$.identity.profileId') = ?2 \
                   AND json_extract(envelope, '$.identity.backendId') = ?3",
                rusqlite::params![identity.session_id, identity.profile_id, backend],
                |row| row.get(0),
            )
            .map_err(|error| classify_sqlite(&error))?;
        if through <= 0 {
            continue;
        }
        let mut cutoffs = serde_json::Map::new();
        let mut cutoff_statement = connection
            .prepare(
                "SELECT branch_id, MAX(sequence) FROM events \
                 WHERE session_id = ?1 \
                   AND json_extract(envelope, '$.identity.profileId') = ?2 \
                   AND json_extract(envelope, '$.identity.backendId') = ?3 \
                 GROUP BY branch_id",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let cutoff_rows = cutoff_statement
            .query_map(
                rusqlite::params![identity.session_id, identity.profile_id, backend],
                |row| Ok((row.get::<_, String>(0)?, row.get::<_, u64>(1)?)),
            )
            .map_err(|error| classify_sqlite(&error))?;
        for row in cutoff_rows {
            let (branch, sequence) = row.map_err(|error| classify_sqlite(&error))?;
            cutoffs.insert(branch, json!(sequence));
        }
        drop(cutoff_statement);
        crate::recovery::record_audit(
            connection,
            crate::history_memory::INVALIDATION,
            &json!({
                "sessionId": identity.session_id,
                "profileId": identity.profile_id,
                "backendId": backend,
                "throughRowId": through,
                "mode": mode,
                "branchCutoffs": cutoffs,
            }),
        )?;
        summary.backends.push(backend);
    }
    Ok(summary)
}

/// Whether this branch has no own-domain event at all and every event it still holds
/// belongs to a legacy lane domain being cleared in the same transaction.
pub(crate) fn branch_is_cleared_legacy_lane_only(
    connection: &Connection,
    identity: &Identity,
    branch_id: &str,
    cleared_backends: &[String],
) -> Result<bool, StoreError> {
    if cleared_backends.is_empty() {
        return Ok(false);
    }
    let own: i64 = connection
        .query_row(
            "SELECT COUNT(*) FROM events \
             WHERE session_id = ?1 AND branch_id = ?2 \
               AND json_extract(envelope, '$.identity.profileId') = ?3 \
               AND json_extract(envelope, '$.identity.backendId') = ?4",
            rusqlite::params![
                identity.session_id,
                branch_id,
                identity.profile_id,
                identity.backend_id
            ],
            |row| row.get(0),
        )
        .map_err(|error| classify_sqlite(&error))?;
    if own != 0 {
        return Ok(false);
    }
    let mut statement = connection
        .prepare(
            "SELECT DISTINCT json_extract(envelope, '$.identity.backendId') FROM events \
             WHERE session_id = ?1 AND branch_id = ?2 \
               AND json_extract(envelope, '$.identity.profileId') = ?3",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(
            rusqlite::params![identity.session_id, branch_id, identity.profile_id],
            |row| row.get::<_, Option<String>>(0),
        )
        .map_err(|error| classify_sqlite(&error))?;
    let mut any_cleared = false;
    for row in rows {
        let Some(backend) = non_empty_backend(row.map_err(|error| classify_sqlite(&error))?) else {
            return Ok(false);
        };
        if !cleared_backends.contains(&backend) {
            return Ok(false);
        }
        any_cleared = true;
    }
    Ok(any_cleared)
}

/// The highest `task_results` row id of a genuinely un-eventized index row in this session
/// at the moment of a clear/delete. Later legacy fallback reads compare against it so the
/// old index cannot reappear through the compatibility path after the boundary commits.
pub(crate) fn legacy_result_index_cutoff_in_tx(
    connection: &Connection,
    session_id: &str,
) -> Result<i64, StoreError> {
    connection
        .query_row(
            "SELECT COALESCE(MAX(r.rowid), 0) FROM task_results r \
             JOIN turns t ON t.turn_id = r.parent_turn_id \
             WHERE t.session_id = ?1 AND r.lane_event_id IS NULL",
            rusqlite::params![session_id],
            |row| row.get(0),
        )
        .map_err(|error| classify_sqlite(&error))
}

/// Establishes the same `history_memory_invalidated` boundary a clear writes for every
/// provable legacy lane history domain in this session.
pub fn clear_foreign_lane_backends(
    store: &Store,
    identity: &Identity,
    mode: &str,
) -> Result<usize, StoreError> {
    let identity = identity.clone();
    let mode = mode.to_string();
    store.inner.writer.run(move |connection| {
        let transaction = connection
            .transaction()
            .map_err(|error| classify_sqlite(&error))?;
        let cleared = record_legacy_lane_boundaries_in_tx(&transaction, &identity, &mode)?
            .backends
            .len();
        transaction
            .commit()
            .map_err(|error| classify_sqlite(&error))?;
        Ok(cleared)
    })
}

fn branch_lane_identity(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    turn_id: &str,
) -> Result<Identity, StoreError> {
    let profile = connection
        .query_row(
            "SELECT value FROM meta WHERE key = 'profile_id'",
            [],
            |row| row.get::<_, String>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?
        .unwrap_or_else(|| "profile:default".to_string());
    let epoch = connection
        .query_row(
            "SELECT value FROM meta WHERE key = 'instance_epoch'",
            [],
            |row| row.get::<_, String>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?
        .and_then(|value| value.parse::<u64>().ok())
        .unwrap_or(1)
        .max(1);
    let backend = branch_history_backend(connection, &profile, session_id, branch_id)?;
    let mut identity = Identity::new(
        &profile,
        &format!("instance:{epoch}"),
        epoch,
        &backend,
        session_id,
        branch_id,
    );
    identity.turn_id = if turn_id.trim().is_empty() {
        None
    } else {
        Some(turn_id.to_string())
    };
    Ok(identity)
}

fn lane_event_id(prefix: &str, identity: &Identity, task_id: &str, revision: u64) -> String {
    let seed = format!(
        "{}|{}|{}|{}|{}",
        identity.profile_id, identity.session_id, identity.branch_id, task_id, revision
    );
    let digest = pet_kernel::canonical::sha256_hex(seed.as_bytes());
    format!("event:{prefix}-{}", &digest[..32])
}

fn result_event_payload(row: &TaskResultRow, origin: Option<&str>) -> Value {
    json!({
        "kind": TASK_RESULT_EVENT_KIND,
        "taskId": row.task_id,
        "resultRevision": row.result_revision,
        "parentTurnId": row.parent_turn_id,
        "resultKind": row.kind,
        "summary": text_or_null(&row.summary),
        "resultRef": text_or_null(&row.result_ref),
        "artifactRefs": text_or_null(&row.artifact_refs),
        "verificationState": text_or_null(&row.verification_state),
        "baseDigest": text_or_null(&row.base_digest),
        "changedPaths": text_or_null(&row.changed_paths),
        "requestsUsed": row.requests_used,
        "recordedAt": text_or_null(&row.recorded_at),
        "origin": origin.map(text_or_null).unwrap_or(Value::Null),
    })
}

/// One lane event made durable inside a task transaction.
///
/// Publication is deliberately **not** done here: the caller commits the task row, index and
/// event atomically, then publishes through the Store's branch publication entry while holding
/// the branch gate. `publish_through` is `Some(sequence)` only when this event is not visible
/// yet; an already-published fact returns `None` so a retry publishes and notifies nothing.
pub(crate) struct LaneWrite {
    pub event_id: String,
    pub publish_through: Option<u64>,
}

fn write_lane_event_in_tx(
    connection: &Connection,
    event: NewEvent,
) -> Result<Option<LaneWrite>, StoreError> {
    let event_id = event.event_id.clone();
    let existing: Option<(String, String, Option<String>, i64)> = connection
        .query_row(
            "SELECT envelope, row_digest, published_at, sequence FROM events WHERE event_id = ?1",
            rusqlite::params![event_id],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some((text, digest, published_at, sequence)) = existing {
        let existing_event =
            crate::recovery::decode_envelope(&text, &digest, published_at.as_deref())?;
        if existing_event.payload != event.payload {
            return Err(StoreError::IllegalState(format!(
                "the deterministic id `{event_id}` already names a different fact, so this write is refused instead of replacing it"
            )));
        }
        return Ok(Some(LaneWrite {
            event_id,
            publish_through: published_at.is_none().then_some(sequence.max(0) as u64),
        }));
    }
    let written = crate::write_events(connection, vec![event], None, &[], &[], false)?;
    let Some(envelope) = written.into_iter().next() else {
        return Ok(None);
    };
    Ok(Some(LaneWrite {
        event_id: envelope.event_id,
        publish_through: Some(envelope.sequence),
    }))
}

fn record_result_lane_event(
    connection: &Connection,
    row: &TaskResultRow,
) -> Result<Option<LaneWrite>, StoreError> {
    let Some((session_id, branch_id)) = turn_route(connection, &row.parent_turn_id)? else {
        return Ok(None);
    };
    let origin = task_origin(connection, &row.task_id)?;
    let identity = branch_lane_identity(connection, &session_id, &branch_id, &row.parent_turn_id)?;
    if identity.validate().is_err() {
        return Ok(None);
    }
    let event_id = lane_event_id("task-result", &identity, &row.task_id, row.result_revision);
    let payload = result_event_payload(row, origin.as_deref());
    let recorded_at = if row.recorded_at.trim().is_empty() {
        pet_kernel::time::now_rfc3339_millis()
    } else {
        row.recorded_at.clone()
    };
    write_lane_event_in_tx(
        connection,
        NewEvent {
            event_id,
            category: Category::Branch,
            identity,
            payload,
            recorded_at,
        },
    )
}

pub(crate) fn record_result_acceptance_event(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    turn_id: &str,
    task_id: &str,
    result_revision: u64,
    at: &str,
) -> Result<Option<LaneWrite>, StoreError> {
    let identity = branch_lane_identity(connection, session_id, branch_id, turn_id)?;
    if identity.validate().is_err() {
        return Ok(None);
    }
    let event_id = lane_event_id("task-result-accepted", &identity, task_id, result_revision);
    let payload = json!({
        "kind": TASK_RESULT_ACCEPTED_EVENT_KIND,
        "taskId": task_id,
        "resultRevision": result_revision,
    });
    connection
        .execute_batch("BEGIN IMMEDIATE")
        .map_err(|error| classify_sqlite(&error))?;
    match write_lane_event_in_tx(
        connection,
        NewEvent {
            event_id,
            category: Category::Branch,
            identity,
            payload,
            recorded_at: at.to_string(),
        },
    ) {
        Ok(written) => {
            if let Err(error) = connection.execute_batch("COMMIT") {
                let _ = connection.execute_batch("ROLLBACK");
                return Err(classify_sqlite(&error));
            }
            Ok(written)
        }
        Err(error) => {
            let _ = connection.execute_batch("ROLLBACK");
            Err(error)
        }
    }
}

fn result_row_from_event(event: &EventEnvelope) -> Option<(TaskResultRow, Option<String>)> {
    if event.category != Category::Branch
        || event.payload.get("kind").and_then(Value::as_str) != Some(TASK_RESULT_EVENT_KIND)
    {
        return None;
    }
    let payload = &event.payload;
    let task_id = payload.get("taskId")?.as_str()?.to_string();
    let result_revision = payload.get("resultRevision")?.as_u64()?;
    let parent_turn_id = payload.get("parentTurnId")?.as_str()?.to_string();
    let kind = payload.get("resultKind")?.as_str()?.to_string();
    let summary = payload
        .get("summary")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string();
    let result_ref = payload.get("resultRef")?.as_str()?.to_string();
    let artifact_refs = payload
        .get("artifactRefs")
        .and_then(Value::as_str)
        .unwrap_or("[]")
        .to_string();
    let verification_state = payload.get("verificationState")?.as_str()?.to_string();
    let base_digest = payload
        .get("baseDigest")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string();
    let changed_paths = payload
        .get("changedPaths")
        .and_then(Value::as_str)
        .unwrap_or("[]")
        .to_string();
    let requests_used = payload
        .get("requestsUsed")
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let recorded_at = payload.get("recordedAt")?.as_str()?.to_string();
    let origin = payload
        .get("origin")
        .and_then(Value::as_str)
        .map(str::to_string);
    Some((
        TaskResultRow {
            task_id,
            parent_turn_id,
            result_revision,
            kind,
            summary,
            result_ref,
            artifact_refs,
            verification_state,
            base_digest,
            changed_paths,
            requests_used,
            recorded_at,
            consumed_at: None,
            merge_committed_at: None,
            merge_claim_at: None,
        },
        origin,
    ))
}

fn accepted_from_event(event: &EventEnvelope) -> Option<(String, u64)> {
    if event.category != Category::Branch
        || event.payload.get("kind").and_then(Value::as_str)
            != Some(TASK_RESULT_ACCEPTED_EVENT_KIND)
    {
        return None;
    }
    let task_id = event.payload.get("taskId")?.as_str()?.to_string();
    let revision = event.payload.get("resultRevision")?.as_u64()?;
    Some((task_id, revision))
}

/// Whether the branch's visible lineage states this exact result fact.
pub fn result_event_visible_in(
    events: &[EventEnvelope],
    task_id: &str,
    result_revision: u64,
) -> bool {
    events.iter().any(|event| {
        result_row_from_event(event).is_some_and(|(row, _)| {
            row.task_id == task_id && row.result_revision == result_revision
        })
    })
}

/// Whether the branch's visible lineage already records this result's acceptance.
pub fn result_accepted_in(events: &[EventEnvelope], task_id: &str, result_revision: u64) -> bool {
    events.iter().any(|event| {
        accepted_from_event(event).is_some_and(|(seen_task, seen_revision)| {
            seen_task == task_id && seen_revision == result_revision
        })
    })
}

struct ScopedResult {
    row: TaskResultRow,
    origin: Option<String>,
    accepted: bool,
}

/// Whether a genuinely un-eventized legacy index row was retired by a committed clear/delete.
///
/// The index row carries no event coordinate of its own, so the decision uses the old turn
/// it belongs to: a delete retires every legacy row in the session; a clear recorded by this
/// build pins the exact `task_results` row-id cutoff in its audit; older clear audits fall
/// back to the turn's events and branch cutoff.
fn legacy_result_is_cleared(
    connection: &Connection,
    task_id: &str,
    result_revision: u64,
    parent_turn_id: &str,
    recorded_at: &str,
) -> Result<bool, StoreError> {
    let legacy: Option<i64> = connection
        .query_row(
            "SELECT 1 FROM task_results \
             WHERE task_id = ?1 AND result_revision = ?2 AND lane_event_id IS NULL",
            rusqlite::params![task_id, result_revision as i64],
            |row| row.get(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if legacy.is_none() {
        return Ok(false);
    }
    let profile: Option<String> = connection
        .query_row(
            "SELECT value FROM meta WHERE key = 'profile_id'",
            [],
            |row| row.get(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    let profile = profile.unwrap_or_else(|| "profile:default".to_string());
    let turn: Option<(String, String, String)> = connection
        .query_row(
            "SELECT session_id, branch_id, started_at FROM turns WHERE turn_id = ?1",
            rusqlite::params![parent_turn_id],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    let Some((session_id, branch_id, started_at)) = turn else {
        return Ok(false);
    };
    let deleted: Option<i64> = connection
        .query_row(
            "SELECT 1 FROM recovery_audit \
             WHERE kind = ?1 \
               AND json_extract(detail, '$.sessionId') = ?2 \
               AND json_extract(detail, '$.profileId') = ?3 \
               AND json_extract(detail, '$.mode') = 'delete' LIMIT 1",
            rusqlite::params![crate::history_memory::INVALIDATION, session_id, profile],
            |row| row.get(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if deleted.is_some() {
        return Ok(true);
    }
    let cutoff: i64 = connection
        .query_row(
            "SELECT COALESCE(MAX(CAST(json_extract(detail, '$.legacyIndexThroughRowId') AS INTEGER)), 0) \
             FROM recovery_audit \
             WHERE kind = ?1 \
               AND json_extract(detail, '$.sessionId') = ?2 \
               AND json_extract(detail, '$.profileId') = ?3 \
               AND json_type(detail, '$.legacyIndexThroughRowId') = 'integer'",
            rusqlite::params![crate::history_memory::INVALIDATION, session_id, profile],
            |row| row.get(0),
        )
        .map_err(|error| classify_sqlite(&error))?;
    if cutoff > 0 {
        let row_id: Option<i64> = connection
            .query_row(
                "SELECT rowid FROM task_results WHERE task_id = ?1 AND result_revision = ?2",
                rusqlite::params![task_id, result_revision as i64],
                |row| row.get(0),
            )
            .optional()
            .map_err(|error| classify_sqlite(&error))?;
        if row_id.is_some_and(|row_id| row_id <= cutoff) {
            return Ok(true);
        }
    }
    let mut boundaries: BTreeMap<String, (i64, bool)> = BTreeMap::new();
    {
        let mut statement = connection
            .prepare(
                "SELECT backend_id, COALESCE(floor, 0), COALESCE(deleted, 0) \
                 FROM history_boundaries WHERE session_id = ?1 AND profile_id = ?2",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(rusqlite::params![session_id, profile], |row| {
                Ok((
                    row.get::<_, Option<String>>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, i64>(2)?,
                ))
            })
            .map_err(|error| classify_sqlite(&error))?;
        for row in rows {
            let (backend, floor, deleted) = row.map_err(|error| classify_sqlite(&error))?;
            if let Some(backend) = non_empty_backend(backend) {
                boundaries.insert(backend, (floor, deleted != 0));
            }
        }
    }
    if boundaries.is_empty() {
        return Ok(false);
    }
    let mut turn_events: Vec<(Option<String>, i64)> = Vec::new();
    {
        let mut statement = connection
            .prepare(
                "SELECT json_extract(envelope, '$.identity.backendId'), row_id FROM events \
                 WHERE session_id = ?1 AND branch_id = ?2 \
                   AND (turn_id = ?3 OR (turn_id IS NULL \
                     AND json_extract(envelope, '$.identity.turnId') = ?3))",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![session_id, branch_id, parent_turn_id],
                |row| Ok((row.get::<_, Option<String>>(0)?, row.get::<_, i64>(1)?)),
            )
            .map_err(|error| classify_sqlite(&error))?;
        for row in rows {
            turn_events.push(row.map_err(|error| classify_sqlite(&error))?);
        }
    }
    if !turn_events.is_empty() {
        return Ok(turn_events.iter().all(|(backend, row_id)| {
            backend
                .as_deref()
                .and_then(|backend| boundaries.get(backend))
                .is_some_and(|(floor, deleted)| *deleted || *row_id <= *floor)
        }));
    }
    let row_time = if recorded_at.trim().is_empty() {
        started_at.as_str()
    } else {
        recorded_at
    };
    let mut audits: Vec<(String, String)> = Vec::new();
    {
        let mut statement = connection
            .prepare(
                "SELECT at, detail FROM recovery_audit \
                 WHERE kind = ?1 \
                   AND json_extract(detail, '$.sessionId') = ?2 \
                   AND json_extract(detail, '$.profileId') = ?3",
            )
            .map_err(|error| classify_sqlite(&error))?;
        let rows = statement
            .query_map(
                rusqlite::params![crate::history_memory::INVALIDATION, session_id, profile],
                |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
            )
            .map_err(|error| classify_sqlite(&error))?;
        for row in rows {
            audits.push(row.map_err(|error| classify_sqlite(&error))?);
        }
    }
    for (at, detail) in audits {
        let Ok(detail) = serde_json::from_str::<Value>(&detail) else {
            continue;
        };
        let Some(cutoffs) = detail["branchCutoffs"].as_object() else {
            continue;
        };
        if !cutoffs.contains_key(&branch_id) {
            continue;
        }
        if detail["mode"].as_str() == Some("delete") || at.as_str() >= row_time {
            return Ok(true);
        }
    }
    Ok(false)
}

fn filter_cleared_legacy_results(
    connection: &Connection,
    rows: Vec<TaskResultRow>,
) -> Result<Vec<TaskResultRow>, StoreError> {
    let mut visible = Vec::with_capacity(rows.len());
    for row in rows {
        if legacy_result_is_cleared(
            connection,
            &row.task_id,
            row.result_revision,
            &row.parent_turn_id,
            &row.recorded_at,
        )? {
            continue;
        }
        visible.push(row);
    }
    Ok(visible)
}

/// What one task read materialised and what it returned, counted at the read boundary rather
/// than after filtering: a row that is decoded and then filtered out still cost a read.
#[derive(Clone, Copy, Debug, Default)]
pub(crate) struct TaskReadTally {
    pub materialized: usize,
    pub returned: usize,
}

fn project_scope_results(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    events: &[EventEnvelope],
    tally: &mut TaskReadTally,
) -> Result<Vec<ScopedResult>, StoreError> {
    let mut event_rows: BTreeMap<(String, u64), (TaskResultRow, Option<String>)> = BTreeMap::new();
    let mut accepted: BTreeSet<(String, u64)> = BTreeSet::new();
    let consumed = consumed_receipts(events);
    for event in events {
        if let Some((row, origin)) = result_row_from_event(event) {
            event_rows.insert((row.task_id.clone(), row.result_revision), (row, origin));
        } else if let Some(key) = accepted_from_event(event) {
            accepted.insert(key);
        }
    }
    let event_keys: BTreeSet<(String, u64)> = event_rows.keys().cloned().collect();
    let mut out = Vec::with_capacity(event_rows.len());
    for ((task_id, revision), (mut row, origin)) in event_rows {
        let indexed: Option<(Option<String>, Option<String>, Option<String>)> = connection
            .query_row(
                "SELECT consumed_at, merge_committed_at, merge_claim_at FROM task_results \
                 WHERE task_id = ?1 AND result_revision = ?2",
                rusqlite::params![task_id, revision as i64],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .optional()
            .map_err(|error| classify_sqlite(&error))?;
        if let Some((consumed_at, merge_committed_at, merge_claim_at)) = indexed {
            row.consumed_at = consumed_at;
            row.merge_committed_at = merge_committed_at;
            row.merge_claim_at = merge_claim_at;
        }
        let is_accepted = accepted.contains(&(task_id.clone(), revision))
            || consumed.contains(&result_receipt(&task_id, revision));
        tally.materialized += 1;
        out.push(ScopedResult {
            row,
            origin,
            accepted: is_accepted,
        });
    }
    let mut legacy = connection
        .prepare(
            "SELECT r.task_id, r.parent_turn_id, r.result_revision, r.kind, r.summary, \
                    r.result_ref, r.artifact_refs, r.verification_state, r.base_digest, \
                    r.changed_paths, r.requests_used, r.recorded_at, r.consumed_at, \
                    r.merge_committed_at, r.merge_claim_at, \
                    (r.context_accepted_at IS NOT NULL), c.origin \
             FROM task_results r \
             JOIN turns t ON t.turn_id = r.parent_turn_id \
             LEFT JOIN task_children c ON c.task_id = r.task_id \
             WHERE t.session_id = ?1 AND t.branch_id = ?2 \
               AND r.lane_event_id IS NULL \
             ORDER BY r.recorded_at ASC, r.task_id ASC, r.result_revision ASC",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = legacy
        .query_map(rusqlite::params![session_id, branch_id], |row| {
            let result = result_from_row(row)?;
            let accepted: i64 = row.get(15)?;
            let origin: Option<String> = row.get(16)?;
            Ok((result, accepted != 0, origin))
        })
        .map_err(|error| classify_sqlite(&error))?;
    let mut legacy_rows = Vec::new();
    for row in rows {
        let (result, accepted, origin) = row.map_err(|error| classify_sqlite(&error))?;
        if event_keys.contains(&(result.task_id.clone(), result.result_revision)) {
            continue;
        }
        if legacy_result_is_cleared(
            connection,
            &result.task_id,
            result.result_revision,
            &result.parent_turn_id,
            &result.recorded_at,
        )? {
            continue;
        }
        let consumed_fact =
            consumed.contains(&result_receipt(&result.task_id, result.result_revision));
        tally.materialized += 1;
        legacy_rows.push(ScopedResult {
            row: result,
            origin,
            accepted: accepted || consumed_fact,
        });
    }
    out.extend(legacy_rows);
    out.sort_by(|left, right| {
        (
            &left.row.recorded_at,
            &left.row.task_id,
            left.row.result_revision,
        )
            .cmp(&(
                &right.row.recorded_at,
                &right.row.task_id,
                right.row.result_revision,
            ))
    });
    Ok(out)
}

/// Results of one scope, replayed from the branch lineage plus legacy index rows.
pub fn results_in_scope_with_events(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    events: &[EventEnvelope],
) -> Result<Vec<TaskResultRow>, StoreError> {
    let mut tally = TaskReadTally::default();
    results_in_scope_with_events_tallied(connection, session_id, branch_id, events, &mut tally)
}

pub(crate) fn results_in_scope_with_events_tallied(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    events: &[EventEnvelope],
    tally: &mut TaskReadTally,
) -> Result<Vec<TaskResultRow>, StoreError> {
    let rows: Vec<TaskResultRow> =
        project_scope_results(connection, session_id, branch_id, events, tally)?
            .into_iter()
            .map(|projected| projected.row)
            .collect();
    tally.returned += rows.len();
    Ok(rows)
}

/// Unaccepted results of one scope, replayed from the branch lineage plus legacy index rows.
pub fn unaccepted_in_scope_with_events(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    events: &[EventEnvelope],
) -> Result<Vec<TaskResultRow>, StoreError> {
    let mut tally = TaskReadTally::default();
    unaccepted_in_scope_with_events_tallied(connection, session_id, branch_id, events, &mut tally)
}

pub(crate) fn unaccepted_in_scope_with_events_tallied(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    events: &[EventEnvelope],
    tally: &mut TaskReadTally,
) -> Result<Vec<TaskResultRow>, StoreError> {
    let rows: Vec<TaskResultRow> =
        project_scope_results(connection, session_id, branch_id, events, tally)?
            .into_iter()
            .filter(|projected| {
                !projected.accepted && projected.origin.as_deref() != Some("auto_reviewer")
            })
            .map(|projected| projected.row)
            .collect();
    tally.returned += rows.len();
    Ok(rows)
}

/// Whether a legacy (no event yet) result row is unaccepted in this exact scope.
pub(crate) fn legacy_unaccepted_result_in_scope(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    task_id: &str,
    result_revision: u64,
) -> Result<bool, StoreError> {
    let found: Option<(String, String)> = connection
        .query_row(
            "SELECT r.parent_turn_id, r.recorded_at FROM task_results r \
             JOIN turns t ON t.turn_id = r.parent_turn_id \
             LEFT JOIN task_children c ON c.task_id = r.task_id \
             WHERE t.session_id = ?1 AND t.branch_id = ?2 \
               AND r.lane_event_id IS NULL \
               AND r.task_id = ?3 AND r.result_revision = ?4 \
               AND r.context_accepted_at IS NULL \
               AND (c.origin IS NULL OR c.origin != 'auto_reviewer') LIMIT 1",
            rusqlite::params![session_id, branch_id, task_id, result_revision as i64],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    let Some((parent_turn_id, recorded_at)) = found else {
        return Ok(false);
    };
    Ok(!legacy_result_is_cleared(
        connection,
        task_id,
        result_revision,
        &parent_turn_id,
        &recorded_at,
    )?)
}

pub(crate) fn result_parent_turn(
    connection: &Connection,
    task_id: &str,
    result_revision: u64,
) -> Result<Option<String>, StoreError> {
    connection
        .query_row(
            "SELECT parent_turn_id FROM task_results WHERE task_id = ?1 AND result_revision = ?2",
            rusqlite::params![task_id, result_revision as i64],
            |row| row.get::<_, String>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))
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
    let columns = child_columns_with_state("c");
    let sql = format!(
        "SELECT {columns} FROM task_children c WHERE c.parent_turn_id = ?1 \
         ORDER BY c.created_at ASC, c.task_id ASC"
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
    settle_run_with_lane(connection, task_id, generation, state, result, at)
        .map(|(outcome, _)| outcome)
}

pub(crate) fn settle_run_with_lane(
    connection: &Connection,
    task_id: &str,
    generation: u64,
    state: &str,
    result: &TaskResultRow,
    at: &str,
) -> Result<(SettleOutcome, Option<LaneWrite>), StoreError> {
    connection
        .execute_batch("BEGIN IMMEDIATE")
        .map_err(|error| classify_sqlite(&error))?;
    let moved = connection.execute(
        "UPDATE task_children SET state = ?3, updated_at = ?4 \
         WHERE task_id = ?1 AND run_generation = ?2 \
         AND state IN ('spawned', 'queued', 'running')",
        rusqlite::params![task_id, generation as i64, state, at],
    );
    match moved {
        Ok(1) => {}
        Ok(_) => {
            let _ = connection.execute_batch("ROLLBACK");
            return Ok((SettleOutcome::Conflict, None));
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
        Ok(1) => match record_result_lane_event(connection, result) {
            Ok(lane) => {
                if let Some(lane) = &lane {
                    if let Err(error) = mark_result_eventized(
                        connection,
                        &result.task_id,
                        result.result_revision,
                        &lane.event_id,
                    ) {
                        let _ = connection.execute_batch("ROLLBACK");
                        return Err(error);
                    }
                }
                connection
                    .execute_batch("COMMIT")
                    .map_err(|error| classify_sqlite(&error))?;
                Ok((SettleOutcome::Written, lane))
            }
            Err(error) => {
                let _ = connection.execute_batch("ROLLBACK");
                Err(error)
            }
        },
        Ok(other) => {
            let _ = connection.execute_batch("ROLLBACK");
            Err(StoreError::IllegalState(format!(
                "{task_id}: the settlement of run {generation} wrote {other} result rows; \
                 nothing was committed"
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
    filter_cleared_legacy_results(connection, out)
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
    // An automatic reviewer's result is consumed by the turn that asked for it (the review
    // note and findings are durable in that turn); it is never an unread subtask result a later
    // turn is owed. Excluding by origin keeps that true even when the review future was
    // dropped before it could record `context_accepted_at` itself. A model-spawned reviewer is
    // `model_task_spawn` and stays an ordinary result.
    let sql = format!(
        "SELECT {RESULT_COLUMNS} FROM task_results \
         WHERE parent_turn_id = ?1 \
           AND lane_event_id IS NULL \
           AND {CONTEXT_ACCEPTED_COLUMN} IS NULL \
           AND task_id NOT IN (SELECT task_id FROM task_children WHERE origin = 'auto_reviewer') \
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
    filter_cleared_legacy_results(connection, out)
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
         LEFT JOIN task_children c ON c.task_id = r.task_id \
         WHERE t.session_id = ?1 AND t.branch_id = ?2 \
           AND r.lane_event_id IS NULL \
           AND r.{CONTEXT_ACCEPTED_COLUMN} IS NULL \
           AND (c.origin IS NULL OR c.origin != 'auto_reviewer') \
         ORDER BY r.recorded_at ASC, r.task_id ASC, r.result_revision ASC"
    );
    let rows = read_results(connection, &sql, session_id, branch_id)?;
    filter_cleared_legacy_results(connection, rows)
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
    let columns = child_columns_with_state("c");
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
                 AND r.lane_event_id IS NULL \
               ORDER BY r.recorded_at ASC, r.task_id ASC, r.result_revision ASC";
    let rows = read_results(connection, sql, session_id, branch_id)?;
    filter_cleared_legacy_results(connection, rows)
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

/// One unaccepted result as a wait needs it: the identity of the receipt, not its detail.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UnacceptedReceipt {
    pub task_id: String,
    pub result_revision: u64,
    /// The recorded outcome kind (`committed`, `failed`, `cancelled`, …). A cancellation is
    /// carried here so the caller can leave it out without reading the row.
    pub kind: String,
}

/// The receipts one parent scope has not been shown yet, without materialising their detail.
///
/// The branch lineage is the truth: a result is unread when its lane record is visible in the
/// lineage and neither an acceptance record nor a consumption receipt names it. Legacy index
/// rows (a result written before the lane existed) are appended from the index, so an old store
/// is not silently short of its own results.
pub fn unaccepted_receipts_in_scope(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    events: &[EventEnvelope],
) -> Result<Vec<UnacceptedReceipt>, StoreError> {
    let mut tally = TaskReadTally::default();
    unaccepted_receipts_in_scope_tallied(connection, session_id, branch_id, events, &mut tally)
}

pub(crate) fn unaccepted_receipts_in_scope_tallied(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    events: &[EventEnvelope],
    tally: &mut TaskReadTally,
) -> Result<Vec<UnacceptedReceipt>, StoreError> {
    let consumed = consumed_receipts(events);
    let mut accepted: BTreeSet<(String, u64)> = BTreeSet::new();
    let mut records: BTreeMap<(String, u64), (String, Option<String>)> = BTreeMap::new();
    for event in events {
        if let Some((row, origin)) = result_row_from_event(event) {
            if !records.contains_key(&(row.task_id.clone(), row.result_revision)) {
                tally.materialized += 1;
            }
            records
                .entry((row.task_id, row.result_revision))
                .or_insert((row.kind, origin));
        } else if let Some(key) = accepted_from_event(event) {
            accepted.insert(key);
        }
    }
    let mut out = Vec::with_capacity(records.len());
    for ((task_id, result_revision), (kind, origin)) in &records {
        let key = (task_id.clone(), *result_revision);
        if accepted.contains(&key)
            || consumed.contains(&result_receipt(task_id, *result_revision))
            || origin.as_deref() == Some("auto_reviewer")
        {
            continue;
        }
        out.push(UnacceptedReceipt {
            task_id: task_id.clone(),
            result_revision: *result_revision,
            kind: kind.clone(),
        });
    }
    let mut statement = connection
        .prepare(
            "SELECT r.task_id, r.result_revision, r.kind, r.parent_turn_id, r.recorded_at \
             FROM task_results r \
             JOIN turns t ON t.turn_id = r.parent_turn_id \
             LEFT JOIN task_children c ON c.task_id = r.task_id \
             WHERE t.session_id = ?1 AND t.branch_id = ?2 \
               AND r.lane_event_id IS NULL \
               AND r.context_accepted_at IS NULL \
               AND (c.origin IS NULL OR c.origin != 'auto_reviewer') \
             ORDER BY r.recorded_at ASC, r.task_id ASC, r.result_revision ASC",
        )
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(rusqlite::params![session_id, branch_id], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, i64>(1)?.max(0) as u64,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
                row.get::<_, String>(4)?,
            ))
        })
        .map_err(|error| classify_sqlite(&error))?;
    for row in rows {
        let (task_id, result_revision, kind, parent_turn_id, recorded_at) =
            row.map_err(|error| classify_sqlite(&error))?;
        tally.materialized += 1;
        if records.contains_key(&(task_id.clone(), result_revision))
            || consumed.contains(&result_receipt(&task_id, result_revision))
        {
            continue;
        }
        if legacy_result_is_cleared(
            connection,
            &task_id,
            result_revision,
            &parent_turn_id,
            &recorded_at,
        )? {
            continue;
        }
        out.push(UnacceptedReceipt {
            task_id,
            result_revision,
            kind,
        });
    }
    tally.returned += out.len();
    Ok(out)
}

/// The ids of the children still running in one parent scope.
///
/// Ids only: a wait decides "is anything still running" and "is this id running", and neither
/// question needs the row's brief, model binding or snapshot.
pub fn running_children_in_scope(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
) -> Result<Vec<String>, StoreError> {
    let mut statement = connection
        .prepare(&format!(
            "SELECT c.task_id FROM task_children c \
             JOIN turns t ON t.turn_id = c.parent_turn_id \
             WHERE c.parent_session_id = ?1 AND t.branch_id = ?2 \
               AND ({}) IN ('spawned', 'queued', 'running', '{}') \
             ORDER BY c.created_at ASC, c.task_id ASC",
            pending_publication_state("c"),
            PENDING_PUBLICATION_STATE
        ))
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(rusqlite::params![session_id, branch_id], |row| {
            row.get::<_, String>(0)
        })
        .map_err(|error| classify_sqlite(&error))?;
    let mut out = Vec::new();
    for row in rows {
        out.push(row.map_err(|error| classify_sqlite(&error))?);
    }
    Ok(out)
}

/// One child's state, when that scope owns the row.
pub fn child_state_in_scope(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    task_id: &str,
) -> Result<Option<String>, StoreError> {
    connection
        .query_row(
            &format!(
                "SELECT {} FROM task_children c \
                 JOIN turns t ON t.turn_id = c.parent_turn_id \
                 WHERE c.parent_session_id = ?1 AND t.branch_id = ?2 AND c.task_id = ?3",
                pending_publication_state("c")
            ),
            rusqlite::params![session_id, branch_id, task_id],
            |row| row.get::<_, String>(0),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))
}

fn overlay_result_index_fields(
    connection: &Connection,
    row: &mut TaskResultRow,
) -> Result<(), StoreError> {
    let indexed: Option<(Option<String>, Option<String>, Option<String>)> = connection
        .query_row(
            "SELECT consumed_at, merge_committed_at, merge_claim_at FROM task_results \
             WHERE task_id = ?1 AND result_revision = ?2",
            rusqlite::params![row.task_id, row.result_revision as i64],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    if let Some((consumed_at, merge_committed_at, merge_claim_at)) = indexed {
        row.consumed_at = consumed_at;
        row.merge_committed_at = merge_committed_at;
        row.merge_claim_at = merge_claim_at;
    }
    Ok(())
}

/// One exact result visible in this branch's lineage, materialised from the lane record.
///
/// A result recorded under an ancestor turn is visible on a forked branch even though the
/// `turns` row names the ancestor branch, so the exact lookup must not require
/// `turns.branch_id = current`.
pub(crate) fn visible_result_row(
    connection: &Connection,
    events: &[EventEnvelope],
    task_id: &str,
    result_revision: u64,
) -> Result<Option<TaskResultRow>, StoreError> {
    for event in events {
        let Some((mut row, _)) = result_row_from_event(event) else {
            continue;
        };
        if row.task_id == task_id && row.result_revision == result_revision {
            overlay_result_index_fields(connection, &mut row)?;
            return Ok(Some(row));
        }
    }
    Ok(None)
}

/// The newest result of one task visible in this branch's lineage.
pub(crate) fn visible_latest_result_row(
    connection: &Connection,
    events: &[EventEnvelope],
    task_id: &str,
) -> Result<Option<TaskResultRow>, StoreError> {
    let mut latest: Option<TaskResultRow> = None;
    for event in events {
        let Some((row, _)) = result_row_from_event(event) else {
            continue;
        };
        if row.task_id != task_id {
            continue;
        }
        if latest
            .as_ref()
            .is_none_or(|current| row.result_revision > current.result_revision)
        {
            latest = Some(row);
        }
    }
    if let Some(row) = latest.as_mut() {
        overlay_result_index_fields(connection, row)?;
    }
    Ok(latest)
}

/// One exact result of one scope.
pub fn result_in_scope(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    task_id: &str,
    result_revision: u64,
) -> Result<Option<TaskResultRow>, StoreError> {
    const SQL: &str = concat!(
        "SELECT r.task_id, r.parent_turn_id, r.result_revision, r.kind, r.summary, ",
        "r.result_ref, r.artifact_refs, r.verification_state, r.base_digest, ",
        "r.changed_paths, r.requests_used, r.recorded_at, r.consumed_at, ",
        "r.merge_committed_at, r.merge_claim_at ",
        "FROM task_results r JOIN turns t ON t.turn_id = r.parent_turn_id ",
        "WHERE t.session_id = ?1 AND t.branch_id = ?2 AND r.task_id = ?3 ",
        "AND r.lane_event_id IS NULL ",
        "AND r.result_revision = ?4"
    );
    let row = connection
        .query_row(
            SQL,
            rusqlite::params![session_id, branch_id, task_id, result_revision as i64],
            result_from_row,
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    match row {
        Some(row)
            if !legacy_result_is_cleared(
                connection,
                &row.task_id,
                row.result_revision,
                &row.parent_turn_id,
                &row.recorded_at,
            )? =>
        {
            Ok(Some(row))
        }
        _ => Ok(None),
    }
}

/// A task's newest result in one scope.
pub fn latest_result_in_scope(
    connection: &Connection,
    session_id: &str,
    branch_id: &str,
    task_id: &str,
) -> Result<Option<TaskResultRow>, StoreError> {
    const SQL: &str = concat!(
        "SELECT r.task_id, r.parent_turn_id, r.result_revision, r.kind, r.summary, ",
        "r.result_ref, r.artifact_refs, r.verification_state, r.base_digest, ",
        "r.changed_paths, r.requests_used, r.recorded_at, r.consumed_at, ",
        "r.merge_committed_at, r.merge_claim_at ",
        "FROM task_results r JOIN turns t ON t.turn_id = r.parent_turn_id ",
        "WHERE t.session_id = ?1 AND t.branch_id = ?2 AND r.task_id = ?3 ",
        "AND r.lane_event_id IS NULL ",
        "ORDER BY r.result_revision DESC LIMIT 1"
    );
    let row = connection
        .query_row(
            SQL,
            rusqlite::params![session_id, branch_id, task_id],
            result_from_row,
        )
        .optional()
        .map_err(|error| classify_sqlite(&error))?;
    match row {
        Some(row)
            if !legacy_result_is_cleared(
                connection,
                &row.task_id,
                row.result_revision,
                &row.parent_turn_id,
                &row.recorded_at,
            )? =>
        {
            Ok(Some(row))
        }
        _ => Ok(None),
    }
}

/// One turn's children as the closing wait judges them: detached flag and state only.
///
/// The join rule itself stays with the delivery predicate the ledger owns; this read only
/// stops the closing wait from materialising every column of every row it counts.
pub fn join_states_of(
    connection: &Connection,
    parent_turn_id: &str,
) -> Result<Vec<(bool, String)>, StoreError> {
    let mut statement = connection
        .prepare(&format!(
            "SELECT COALESCE(c.detached, 0) != 0, {} FROM task_children c \
             WHERE c.parent_turn_id = ?1",
            pending_publication_state("c")
        ))
        .map_err(|error| classify_sqlite(&error))?;
    let rows = statement
        .query_map(rusqlite::params![parent_turn_id], |row| {
            Ok((row.get::<_, i64>(0)? != 0, row.get::<_, String>(1)?))
        })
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
             WHERE task_id = ?1 AND result_revision = ?2 AND context_accepted_at IS NULL \
               AND lane_event_id IS NULL",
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
