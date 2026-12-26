//! The durable answer for a child this process no longer holds (§16.7, T1 历史读).
//!
//! `HarnessTaskPort::read` answers a live child from the service. When the child is not in this
//! process any more, this module projects `task_children` and `task_results` into a `taskRead`
//! answer and attaches the usage recorded on the child's turn terminals.
//!
//! Three properties it owns, each one checkable from outside:
//!
//! * **The parent identity is checked, not assumed.** The lookup is scoped by the parent turn
//!   (`task_children` is queried by `parent_turn_id`, so another turn's child is not even in the
//!   candidate set) *and* compared with the recorded `parent_session_id`. A caller naming the
//!   right turn from the wrong session is refused with [`TaskError::NotYourChild`] — the same
//!   error, with the same shape, that [`TaskService::child_of`](crate::tasks::TaskService::child_of)
//!   produces for the live child, so a client has one rule for "not yours".
//! * **The answer is the newest complete revision.** `task_results` is ordered by
//!   `result_revision` ASC and may hold several revisions of one child; the answer takes the
//!   highest one and carries its full field set (revision, kind, summary, `resultRef`, artifact
//!   references, verification state, base digest, changed paths, requests used, timestamps), not
//!   the three-field summary the first revision happened to have.
//! * **Reading never moves anything.** No state transition, no recorded result, no consumption
//!   receipt, no cancel: this module takes `&Store` and only reads it. A child that a previous
//!   process left in `running` is reported as `running` — the record's own word — and a history
//!   read does not turn into a stop. FEIYU §16.7: 历史读不要求父回合仍活，不因此放宽取消.
//!
//! Two things this module cannot do yet, and does not pretend to:
//!
//! * **The parent *branch* cannot be compared.** `task_children` has no `parent_branch_id`
//!   column (its columns are in `pet-store/src/tasks.rs`), so a claim is checked on turn +
//!   session only. A turn id is issued for one branch, so a matching turn already pins the
//!   branch; still, the explicit comparison is missing. Wiring it needs `pet-store`
//!   (`tasks::SCHEMA_SQL` + `TaskChildRow` + `record_spawn`) — outside this module's edit range.
//! * **`childIdentity` is answered here** (§16.7 「`taskReadResult` 增 childIdentity 走声明生成
//!   契约」): the contract declares it (`contracts/ipc.schema.json` `$defs.taskReadResult`), the
//!   child's own session *and* branch are the accurate identities, and the live read answers the
//!   same field so a client can subscribe to a child's stream whichever path it took.

use serde_json::{json, Value};

use pet_store::{Store, TaskChildRow, TaskResultRow};

use crate::tasks::model::{namespaced_child_id, TaskIdentity, TaskOrigin};
use crate::tasks::service::TaskError;

/// The parent a durable read claims to be.
///
/// Carried as one value rather than two arguments because the pair is the ownership claim: a
/// caller that names a turn without its session (or the other way round) is answering a
/// different question than the one the record can check.
#[derive(Clone, Copy, Debug)]
pub struct DurableParent<'a> {
    pub turn_id: &'a str,
    pub session_id: &'a str,
}

/// One child as the durable record knows it, or `None` when this parent turn has no such child.
///
/// `None` is "nothing to answer from here", never "the child does not exist": the caller still
/// owns the refusal (`UnknownTask` / `NotYourChild` from the live record), and this module must
/// not turn an unknown child into an empty view.
pub fn durable_child(
    store: &Store,
    parent: &DurableParent<'_>,
    task_id: &str,
) -> Result<Option<Value>, TaskError> {
    let task_id = task_id.trim();
    if task_id.is_empty() {
        return Ok(None);
    }
    // Scoped by the parent turn before anything else: another turn's child is never a candidate,
    // so a cross-parent read cannot be rescued by a matching id.
    let rows = store
        .task_children(parent.turn_id)
        .map_err(|error| TaskError::Store(error.to_string()))?;
    // `task_id` is the table's primary key, so at most one row can match.
    let Some(row) = rows.into_iter().find(|row| row.task_id == task_id) else {
        return Ok(None);
    };

    // The same rule as `TaskService::child_of`: a recorded session must match, and an empty one
    // is not a mismatch — a row written without a session carries the turn as its whole evidence,
    // and refusing on a field the record never held would make recorded history unreadable.
    if !row.parent_session_id.is_empty() && row.parent_session_id != parent.session_id {
        return Err(TaskError::NotYourChild {
            task_id: row.task_id,
            parent_turn_id: row.parent_turn_id,
        });
    }

    // The newest revision visible in the branch's current history, not the first row and not
    // the raw `task_results` index: a cleared boundary, retention or an unpublished lane event
    // hides an eventized result, and the legacy index must not resurrect it. A turn row is what
    // carries the session/branch coordinates; a row seeded without one keeps the old lookup.
    let results = match store
        .turn(&row.parent_turn_id)
        .map_err(|error| TaskError::Store(error.to_string()))?
    {
        Some(turn) => store
            .task_results_in_scope(&turn.session_id, &turn.branch_id)
            .map_err(|error| TaskError::Store(error.to_string()))?,
        None => store
            .task_results(&row.parent_turn_id)
            .map_err(|error| TaskError::Store(error.to_string()))?,
    };
    let newest = results
        .iter()
        .filter(|result| result.task_id == row.task_id)
        .max_by_key(|result| result.result_revision);

    let mut view = child_view(&row, newest);
    super::usage::attach(Some(store), &mut view);
    Ok(Some(view))
}

/// Every recorded child of one parent turn, projected the way a live child is.
///
/// This is what `task.list` answers with after a restart: the service no longer holds that
/// turn's children in memory (`TaskService::parents` is per-process), and an empty list would
/// claim "this turn had no children" — a fact the durable record contradicts. Ownership is
/// checked by the caller (`HarnessTaskPort::list` compares the caller's session and branch with
/// the turn's own record before asking), and this function only ever reads rows **for that
/// turn**, so a list can never reach another turn's children.
///
/// Nothing here consults the current role or connection directory: the rows carry the snapshot
/// written at spawn, and an old row keeps saying "nobody recorded this".
pub fn durable_children(store: &Store, parent_turn_id: &str) -> Result<Vec<Value>, TaskError> {
    let rows = store
        .task_children(parent_turn_id)
        .map_err(|error| TaskError::Store(error.to_string()))?;
    if rows.is_empty() {
        return Ok(Vec::new());
    }
    let results = match store
        .turn(parent_turn_id)
        .map_err(|error| TaskError::Store(error.to_string()))?
    {
        Some(turn) => store
            .task_results_in_scope(&turn.session_id, &turn.branch_id)
            .map_err(|error| TaskError::Store(error.to_string()))?,
        None => store
            .task_results(parent_turn_id)
            .map_err(|error| TaskError::Store(error.to_string()))?,
    };
    Ok(rows
        .iter()
        .map(|row| {
            let newest = results
                .iter()
                .filter(|result| result.task_id == row.task_id)
                .max_by_key(|result| result.result_revision);
            let mut view = list_item(row, newest);
            super::usage::attach(Some(store), &mut view);
            view
        })
        .collect())
}

/// Aligns a list/tree's child rows with the branch's current visible result history.
///
/// A live service answers from its in-memory child slots, which can outlive a clear boundary
/// or a retention pass; the durable path projects the same `result` field from the visible
/// lineage. Both callers (`task.list` for the model and the RPC port) apply this one function
/// so a cleared, retained-away or still-unpublished result is never shown by either reader.
pub(crate) fn align_tree_results(
    store: &Store,
    session_id: &str,
    branch_id: &str,
    tree: &mut Value,
) -> Result<(), TaskError> {
    let Some(children) = tree.get_mut("children").and_then(Value::as_array_mut) else {
        return Ok(());
    };
    if children.is_empty() {
        return Ok(());
    }
    let results = store
        .task_results_in_scope(session_id, branch_id)
        .map_err(|error| TaskError::Store(error.to_string()))?;
    for child in children {
        let Some(task_id) = child["taskId"].as_str().map(str::to_string) else {
            continue;
        };
        let newest = results
            .iter()
            .filter(|result| result.task_id == task_id)
            .max_by_key(|result| result.result_revision);
        let child_session = child["childSessionId"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        child["result"] = match newest {
            Some(row) => result_view(row, &child_session),
            None => Value::Null,
        };
    }
    Ok(())
}

/// Marks a list answer as unreadable and drops every result the current scope did not prove.
///
/// A result left in the live tree before a failed scope read was not checked against the
/// branch's visible history, so it must not be handed to the model or the wire. The next
/// successful read rebuilds the tree from the service and restores whatever is still visible.
pub(crate) fn mark_tree_read_failed(tree: &mut Value, reason: String) {
    tree["readFailed"] = json!(true);
    tree["readFailureReason"] = json!(reason);
    tree["childrenUsage"] = Value::Null;
    if let Some(children) = tree.get_mut("children").and_then(Value::as_array_mut) {
        for child in children {
            child["result"] = Value::Null;
        }
    }
}

/// `durable_children` for a service that may not have a store attached.
///
/// A service without a store never wrote a spawn row, so "no durable children" is the honest
/// answer there, not an error: the in-memory children are the only ones it ever had.
///
/// A store that **cannot be read** is an `Err(reason)`: the caller says so in the reply (the
/// `taskListResult` `readFailed`/`readFailureReason` fields) instead of putting an object that
/// is not a child into `children`. The list keeps its one item shape whether the read worked
/// or not.
pub(crate) fn durable_children_for(
    service: &crate::tasks::service::TaskService,
    parent_turn_id: &str,
) -> Result<Vec<Value>, String> {
    match service.store_ref() {
        Some(store) => durable_children(store, parent_turn_id)
            .map_err(|error| format!("the task record could not be read: {error}")),
        None => Ok(Vec::new()),
    }
}

/// The one projection of a recorded child, shared by `task.read` and `task.list` so a reader
/// that saw the child in a list sees the same fields when it reads it alone.
fn child_view(row: &TaskChildRow, newest: Option<&TaskResultRow>) -> Value {
    let child_session_id = row.child_session_id.clone();
    // The child's branch is not a column; it is the composition `TaskService::spawn` performs
    // (`namespaced_child_id("branch", child_session_id, task_id)`), so recomputing it reproduces
    // the identity the child actually ran under instead of inventing a new one.
    let child_branch_id = namespaced_child_id("branch", &child_session_id, &row.task_id);
    let child_identity = json!({
        "sessionId": child_session_id,
        "branchId": child_branch_id,
    });
    let result = newest.map(|result| result_view(result, &child_session_id));
    // F2 §13.1: the snapshot the spawn wrote, read back from the row and **only** from the
    // row. Nothing here consults the current role directory: an old row keeps saying "nobody
    // recorded this" even when the directory now has a role with that id and name.
    let identity = TaskIdentity {
        role_id: row.role_id.clone(),
        role_name: row.role_name.clone(),
        role_kind: row.role_kind.clone(),
        role_connection_id: row.role_model_connection_id.clone(),
        role_model_id: row.role_model_id.clone(),
        provider: row.model_provider.clone(),
        connection_id: row.model_connection_id.clone(),
        model_id: row.model_id.clone(),
        protocol: row.model_protocol.clone(),
        config_revision: row.config_revision,
    };
    let time_limits_known = row.wall_clock_ms.is_some() && row.tool_time_ms.is_some();
    let mut view = json!({
        "kind": "taskRead",
        "taskId": row.task_id,
        "parentTurnId": row.parent_turn_id,
        "childSessionId": child_session_id,
        "childIdentity": child_identity,
        "workspaceMode": row.workspace_mode,
        // The record's own word, never a guess. A child a dead process left `running` reads
        // `running`; settling it from here would be a transition this module has no right to.
        // `wire_phase` maps a terminal-unpublished row to an existing non-terminal phase.
        "phase": super::service::delivery::wire_phase(&row.state),
        // A row that predates the column reads `unknown`; provenance is never guessed from the
        // prompt text or the role id.
        "origin": TaskOrigin::parse(row.origin.as_deref()).as_str(),
        // F3B C1: the spawn's own detach authorization, read from the row. A durable `queued`
        // row on a finished turn is waiting for a slot only while this is true.
        "detached": row.detached,
        "reservedRequests": row.reserved_requests,
        "role": identity.role_view(),
        "identity": identity.identity_view(),
        // The resolved bounds are written at spawn by this build. A row written before those
        // columns existed recorded nothing, and `0` now means "no total" — so an unrecorded row
        // says `timeLimitsKnown: false` and carries **no** unlimited flag, rather than being
        // rendered as an unbounded child (FEIYU §16.7: 无记录就明说未记录，不能填 0).
        "wallClockMs": row.wall_clock_ms.unwrap_or(0),
        "toolTimeMs": row.tool_time_ms.unwrap_or(0),
        "timeLimitsKnown": time_limits_known,
        // The row records the **bounds**, not how much of them the child used. An absent field
        // is "not recorded"; `0`/`false` would be a measurement nobody made. (The live view has
        // the running ledger and states both.)
        "toolCalls": Vec::<Value>::new(),
        "toolCallsKnown": false,
        "result": result,
    });
    if let (Some(wall), Some(tool)) = (row.wall_clock_ms, row.tool_time_ms) {
        view["wallClockUnlimited"] = json!(wall == 0);
        view["toolTimeUnlimited"] = json!(tool == 0);
    }
    view
}

/// One recorded child in the **list** item shape.
///
/// `task.list` and `task.read` do not carry the same object: the read answer adds `kind`,
/// `childIdentity` and the child's own tool log, and the published `taskListResult.children`
/// items are `additionalProperties: false` without those keys. Projecting a read object into a
/// list is what put fields into list items the contract forbids.
fn list_item(row: &TaskChildRow, newest: Option<&TaskResultRow>) -> Value {
    let mut view = child_view(row, newest);
    if let Some(object) = view.as_object_mut() {
        for key in [
            "kind",
            "childIdentity",
            "toolCalls",
            "toolCallsKnown",
            "toolCallsTruncated",
        ] {
            object.remove(key);
        }
    }
    view
}

/// One recorded result, complete: the same field set the live `TaskResult::to_view` carries, so a
/// reader that saw the child while it was running sees the settled one with no field it has to
/// renounce.
pub(crate) fn result_view(row: &TaskResultRow, child_session_id: &str) -> Value {
    json!({
        "taskId": row.task_id,
        "parentTurnId": row.parent_turn_id,
        "childSessionId": child_session_id,
        "resultRevision": row.result_revision,
        "status": row.kind,
        "summary": row.summary,
        "resultRef": row.result_ref,
        "artifactRefs": json_column(&row.artifact_refs),
        "verificationState": row.verification_state,
        // Named so nothing downstream can mistake the child's own verdict for the parent's.
        "verificationIndependence": "child_self_report",
        "baseDigest": row.base_digest,
        "changedPaths": json_column(&row.changed_paths),
        "requestsUsed": row.requests_used,
        "recordedAt": row.recorded_at,
        "consumedAt": row.consumed_at,
    })
}

/// A text column that holds JSON.
///
/// `null` — not `[]` — when it does not parse: an unreadable blob means "unknown", and an empty
/// array would be read as "there were none", which is the one thing a durable record must not
/// say by accident.
fn json_column(text: &str) -> Value {
    if text.trim().is_empty() {
        return Value::Null;
    }
    serde_json::from_str(text).unwrap_or(Value::Null)
}

#[cfg(test)]
mod tests {
    //! The counter-examples this module answers, one test each (FEIYU §16.7 判据 779–783, and
    //! `evidence/45/subtask-history-repro/README.md` §5-1 for the durable face).

    use std::path::PathBuf;
    use std::sync::Arc;

    use pet_kernel::ports::BoxFut;
    use pet_kernel::CancelToken;
    use pet_store::{StoreOptions, TaskChildRow};

    use super::*;
    use crate::tasks::service::{
        ChildRunContext, ChildRunOutcome, ChildRunner, TaskConfig, TaskService,
    };

    const TURN: &str = "turn:t1-a";
    const SESSION: &str = "session:s1-a";
    const TASK: &str = "task:7-0001";

    fn temp_root(label: &str) -> PathBuf {
        let root = std::env::temp_dir().join(format!(
            "pet-tasks-stored-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).expect("the temp root is created");
        root
    }

    fn temp_store(label: &str) -> Store {
        Store::open(StoreOptions::new(
            temp_root(label),
            "profile:stored-child",
            "instance:stored-child",
            1,
        ))
        .expect("the store opens")
    }

    fn claim<'a>(turn: &'a str, session: &'a str) -> DurableParent<'a> {
        DurableParent {
            turn_id: turn,
            session_id: session,
        }
    }

    /// A spawn row exactly as `TaskService::spawn` writes it: the child's session is the
    /// composition of the parent session and the task id, and the branch is derived from that
    /// session — which is what makes the identity checkable without a branch column.
    fn seed_child(store: &Store, turn: &str, session: &str, state: &str) {
        store
            .task_record_spawn(TaskChildRow {
                task_id: TASK.to_string(),
                parent_turn_id: turn.to_string(),
                parent_session_id: session.to_string(),
                child_session_id: namespaced_child_id("session", session, TASK),
                workspace_mode: "read_only".to_string(),
                allowed_paths: vec!["notes".to_string()],
                reserved_requests: 3,
                state: state.to_string(),
                created_at: "2026-11-18T00:00:00.000Z".to_string(),
                updated_at: "2026-11-18T00:00:00.000Z".to_string(),
                role_id: None,
                role_name: None,
                role_kind: None,
                role_model_connection_id: None,
                role_model_id: None,
                model_provider: None,
                model_connection_id: None,
                model_id: None,
                model_protocol: None,
                config_revision: None,
                brief: None,
                exec_snapshot: None,
                detached: false,
                wall_clock_ms: None,
                tool_time_ms: None,
                origin: None,
            })
            .expect("the spawn row is recorded");
    }

    fn seed_result(store: &Store, turn: &str, revision: u64) {
        store
            .task_record_result(TaskResultRow {
                task_id: TASK.to_string(),
                parent_turn_id: turn.to_string(),
                result_revision: revision,
                kind: "committed".to_string(),
                summary: format!("revision {revision}"),
                result_ref: format!("task-result://{TASK}/{revision}"),
                artifact_refs: json!([{"kind": "file", "ref": "blob:art"}]).to_string(),
                verification_state: "unverified".to_string(),
                base_digest: "sha256:base".to_string(),
                changed_paths: json!([{"path": "notes/a.md", "change": "added"}]).to_string(),
                requests_used: revision,
                recorded_at: "2026-11-18T00:00:02.000Z".to_string(),
                consumed_at: None,
                merge_committed_at: None,
                merge_claim_at: None,
            })
            .expect("the result row is recorded");
    }

    #[test]
    fn settled_child_without_terminal_keeps_its_result_and_unknown_cost() {
        let store = temp_store("no-terminal");
        seed_child(&store, TURN, SESSION, "settled");
        seed_result(&store, TURN, 1);
        let view = durable_child(&store, &claim(TURN, SESSION), TASK)
            .unwrap()
            .unwrap();
        assert_eq!(view["result"]["requestsUsed"], 1);
        assert_eq!(view.get("usage"), Some(&Value::Null));
        assert_eq!(view["usageUnavailableReason"], "missing_terminal");
        let children = durable_children(&store, TURN).unwrap();
        assert_eq!(children[0].get("usage"), Some(&Value::Null));
    }

    /// A recorded child answers, and the answer is complete rather than the three fields the
    /// first implementation returned.
    #[test]
    fn a_child_this_process_no_longer_holds_reads_from_its_durable_record() {
        let store = temp_store("happy");
        seed_child(&store, TURN, SESSION, "running");
        seed_result(&store, TURN, 1);

        let view = durable_child(&store, &claim(TURN, SESSION), TASK)
            .expect("the record answers")
            .expect("the child is recorded");

        assert_eq!(view["kind"], json!("taskRead"));
        assert_eq!(view["taskId"], json!(TASK));
        assert_eq!(view["parentTurnId"], json!(TURN));
        assert_eq!(
            view["origin"],
            json!("unknown"),
            "a row written before origin existed is unknown, never guessed"
        );
        assert_eq!(
            view["phase"],
            json!("running"),
            "the phase is the recorded one: a read does not settle a child"
        );
        assert_eq!(view["toolCalls"], json!([]));
        assert_eq!(
            view["toolCallsKnown"],
            json!(false),
            "an empty tool log from the durable record is unknown, not 'it called nothing'"
        );

        let result = &view["result"];
        assert_eq!(result["resultRevision"], json!(1));
        assert_eq!(result["status"], json!("committed"));
        assert_eq!(result["summary"], json!("revision 1"));
        assert_eq!(result["resultRef"], json!("task-result://task:7-0001/1"));
        assert_eq!(
            result["artifactRefs"],
            json!([{"kind": "file", "ref": "blob:art"}]),
            "the artifact references are part of the complete answer: {result}"
        );
        assert_eq!(result["verificationState"], json!("unverified"));
        assert_eq!(
            result["verificationIndependence"],
            json!("child_self_report"),
            "the child's own verdict is never promoted to the parent's"
        );
        assert_eq!(result["baseDigest"], json!("sha256:base"));
        assert_eq!(
            result["changedPaths"],
            json!([{"path": "notes/a.md", "change": "added"}])
        );
        assert_eq!(result["requestsUsed"], json!(1));
        assert_eq!(result["recordedAt"], json!("2026-11-18T00:00:02.000Z"));
    }

    /// The original counter-example: `task_results` is ordered oldest first and the first
    /// implementation took the first matching row, so a child with three revisions answered with
    /// revision 1. The answer has to be the newest one, with that revision's own fields.
    #[test]
    fn the_answer_carries_the_newest_revision_not_the_first_row() {
        let store = temp_store("newest-revision");
        seed_child(&store, TURN, SESSION, "settled");
        seed_result(&store, TURN, 1);
        seed_result(&store, TURN, 4);
        seed_result(&store, TURN, 2);

        let view = durable_child(&store, &claim(TURN, SESSION), TASK)
            .expect("the record answers")
            .expect("the child is recorded");

        assert_eq!(
            view["result"]["resultRevision"],
            json!(4),
            "the newest revision wins, not the first row the store returned: {}",
            view["result"]
        );
        assert_eq!(view["result"]["summary"], json!("revision 4"));
        assert_eq!(
            view["result"]["resultRef"],
            json!("task-result://task:7-0001/4")
        );
        assert_eq!(view["result"]["requestsUsed"], json!(4));
    }

    /// The original counter-example: the lookup read `task_children(turn)` and compared nothing,
    /// so a caller that named the right turn from another session got the child's tool log and
    /// result. That caller is not this child's parent and is refused with the live path's error.
    #[test]
    fn another_session_naming_the_same_turn_is_refused() {
        let store = temp_store("other-session");
        seed_child(&store, TURN, SESSION, "settled");
        seed_result(&store, TURN, 1);

        let error = durable_child(&store, &claim(TURN, "session:s1-b"), TASK)
            .expect_err("a caller from another session is not this child's parent");

        assert_eq!(
            error,
            TaskError::NotYourChild {
                task_id: TASK.to_string(),
                parent_turn_id: TURN.to_string(),
            },
            "the same refusal `TaskService::child_of` gives the live child, so a client has one rule"
        );
    }

    /// A different turn naming the same child reads nothing at all: the candidate set is the
    /// caller's own turn, so "borrow somebody else's task id" has no answer to borrow.
    #[test]
    fn another_turn_naming_the_same_child_reads_nothing() {
        let store = temp_store("other-turn");
        seed_child(&store, TURN, SESSION, "settled");
        seed_result(&store, TURN, 1);

        let answer = durable_child(&store, &claim("turn:t2-b", "session:s2-b"), TASK)
            .expect("a turn that owns nothing is answered, not faulted");

        assert!(
            answer.is_none(),
            "the record is scoped by the parent turn, so this names nothing: {answer:?}"
        );
    }

    /// The child's own session and branch, both exact: the session is the recorded one and the
    /// branch is recomputed with the composition `spawn` used.
    #[test]
    fn the_identity_names_the_childs_own_session_and_branch() {
        let store = temp_store("child-identity");
        seed_child(&store, TURN, SESSION, "settled");

        let view = durable_child(&store, &claim(TURN, SESSION), TASK)
            .expect("the record answers")
            .expect("the child is recorded");

        let child_session = namespaced_child_id("session", SESSION, TASK);
        assert_eq!(view["childSessionId"], json!(child_session.clone()));
        assert_eq!(
            view["childIdentity"]["sessionId"],
            json!(child_session.clone())
        );
        assert_eq!(
            view["childIdentity"]["branchId"],
            json!(namespaced_child_id("branch", &child_session, TASK)),
            "the branch is the identity the child actually ran under"
        );
        assert_ne!(
            view["childIdentity"]["branchId"],
            json!(SESSION.to_string()),
            "a child is never given its parent's identity"
        );
        assert!(
            view["result"].is_null(),
            "no recorded result is `null`, never an invented one: {}",
            view["result"]
        );
    }

    /// A row recorded without a parent session still reads: the turn is the whole evidence there
    /// is, exactly the rule `TaskService::child_of` already applies to the live child. Pinned so
    /// that tightening it is a deliberate change, not a silent one.
    #[test]
    fn a_row_without_a_recorded_parent_session_is_still_readable() {
        let store = temp_store("no-session");
        seed_child(&store, TURN, "", "settled");
        seed_result(&store, TURN, 2);

        let view = durable_child(&store, &claim(TURN, "session:anybody"), TASK)
            .expect("an unrecorded session is not a mismatch")
            .expect("the child is recorded");

        assert_eq!(view["result"]["resultRevision"], json!(2));
    }

    /// Reading is not a side effect: the recorded state stays what it was, and no result or
    /// consumption receipt appears because somebody looked.
    #[test]
    fn a_read_does_not_write_the_record() {
        let store = temp_store("read-only");
        seed_child(&store, TURN, SESSION, "running");

        let _first = durable_child(&store, &claim(TURN, SESSION), TASK)
            .expect("the first read answers")
            .expect("the child is recorded");
        let again = durable_child(&store, &claim(TURN, SESSION), TASK)
            .expect("the second read answers")
            .expect("the child is recorded");
        assert_eq!(again["phase"], json!("running"));

        let rows = store
            .task_children(TURN)
            .expect("the spawn rows are readable");
        assert_eq!(rows.len(), 1);
        assert_eq!(
            rows[0].state, "running",
            "a read must not settle, cancel or otherwise move the recorded state"
        );
        let results = store.task_results(TURN).expect("the results are readable");
        assert!(
            results.is_empty(),
            "a read must not record a result of its own: {results:?}"
        );
    }

    struct NoRunner;

    impl ChildRunner for NoRunner {
        fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
            Box::pin(async { ChildRunOutcome::failed("the durable read test never runs a child") })
        }
    }

    /// FEIYU §16.7 779: 历史读不要求父回合仍活，不因此放宽取消. The durable record answers a read
    /// for a turn this process no longer holds, and the same turn still cannot stop the child:
    /// the stop gate is the live record, unchanged.
    #[tokio::test]
    async fn a_durable_read_does_not_make_the_child_cancellable() {
        let store = temp_store("cancel-gate");
        seed_child(&store, TURN, SESSION, "running");
        seed_result(&store, TURN, 1);

        let view = durable_child(&store, &claim(TURN, SESSION), TASK)
            .expect("the record answers")
            .expect("the child is recorded");
        assert_eq!(view["phase"], json!("running"));

        let runner: Arc<dyn ChildRunner> = Arc::new(NoRunner);
        let service = TaskService::new(TaskConfig::new(2), runner, temp_root("cancel-gate-root"));
        let error = service
            .cancel_child(TURN, SESSION, TASK, "user_stop")
            .await
            .expect_err("a child this process does not hold cannot be stopped from its record");

        assert!(
            matches!(error, TaskError::UnknownTask(_)),
            "the cancel gate stayed where it was: {error:?}"
        );
    }

    /// A durable row that never recorded its time limits must say **unknown**, not "unlimited":
    /// under the new reading `0` means "no total", so the two cannot share one shape.
    #[test]
    fn a_record_without_recorded_limits_says_unknown_not_unlimited() {
        let store = temp_store("unknown-limits");
        seed_child(&store, TURN, SESSION, "running");
        let view = durable_child(&store, &claim(TURN, SESSION), TASK)
            .expect("the record answers")
            .expect("the child is recorded");
        assert_eq!(view["timeLimitsKnown"], json!(false));
        assert!(
            view.get("wallClockUnlimited").is_none(),
            "an unrecorded total is not an unlimited one: {view}"
        );
        assert!(
            view.get("toolTimeUnlimited").is_none(),
            "an unrecorded tool total is not an unlimited one: {view}"
        );
    }

    /// A record carries the bounds it was started under, not how much of them the child used.
    /// Field absence is "not recorded"; `0`/`false` would be a measurement nobody made.
    #[test]
    fn a_recorded_child_does_not_invent_how_much_tool_time_it_spent() {
        let store = temp_store("unknown-spent");
        seed_child(&store, TURN, SESSION, "settled");
        let view = durable_child(&store, &claim(TURN, SESSION), TASK)
            .expect("the record answers")
            .expect("the child is recorded");
        assert!(
            view.get("toolTimeSpentMs").is_none(),
            "no ledger, no spent number: {view}"
        );
        assert!(
            view.get("toolTimeExhausted").is_none(),
            "no ledger, no exhausted verdict: {view}"
        );
        let rows = durable_children(&store, TURN).expect("children read");
        assert!(
            rows[0].get("toolTimeSpentMs").is_none() && rows[0].get("toolTimeExhausted").is_none(),
            "the list shape omits the same facts: {}",
            rows[0]
        );
    }

    /// A list that cannot be read says so at the top level and stays an empty list: the old
    /// fallback put `{taskId: null, readFailed: true}` into `children`, which is not a child and
    /// does not satisfy `taskListResult.children`.
    #[test]
    fn a_list_that_cannot_be_read_says_so_without_inventing_a_child() {
        let root = temp_root("list-read-failure");
        let store = Store::open(StoreOptions::new(
            root.clone(),
            "profile:stored-child",
            "instance:stored-child",
            1,
        ))
        .expect("store opens");
        let service = TaskService::new(
            TaskConfig::new(2),
            Arc::new(NoRunner),
            temp_root("list-read-failure-root"),
        )
        .with_store(store.clone());
        // Corrupt the record through a second connection: the service's next durable read is a
        // store error, which is the branch a real damaged record takes.
        let connection =
            rusqlite::Connection::open(pet_store::schema::db_path(&root)).expect("open the store");
        connection
            .execute_batch("DROP TABLE task_children")
            .expect("drop the record");

        let tree = service.tree("turn:no-record");
        assert_eq!(tree["childrenSource"], json!("durable"), "{tree}");
        assert_eq!(tree["readFailed"], json!(true), "{tree}");
        assert!(
            tree["readFailureReason"]
                .as_str()
                .is_some_and(|reason| reason.contains("task record could not be read")),
            "the store's own sentence travels beside the failure: {tree}"
        );
        assert_eq!(
            tree["children"],
            json!([]),
            "an unreadable list is empty, never a fabricated child: {tree}"
        );
    }

    /// `task.list` has its own item shape. A durable row projected as a `taskRead` object put
    /// `kind`/`toolCalls`/`childIdentity` into a list item the published contract forbids.
    #[test]
    fn a_durable_list_item_uses_the_list_shape_not_the_read_shape() {
        let store = temp_store("list-shape");
        seed_child(&store, TURN, SESSION, "running");
        let rows = durable_children(&store, TURN).expect("children read");
        assert_eq!(rows.len(), 1, "{rows:?}");
        let item = &rows[0];
        assert!(
            item.get("kind").is_none(),
            "a list item has no `kind`: {item}"
        );
        assert!(
            item.get("childIdentity").is_none(),
            "a list item has no `childIdentity`: {item}"
        );
        assert!(
            item.get("toolCalls").is_none() && item.get("toolCallsKnown").is_none(),
            "a list item has no tool log: {item}"
        );
        assert_eq!(item["phase"], json!("running"));
        assert_eq!(item["timeLimitsKnown"], json!(false));
    }
}
