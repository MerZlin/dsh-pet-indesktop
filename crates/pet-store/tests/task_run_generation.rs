//! Durable lifecycle: the run a task row describes, and the settlement that must be one write.
//!
//! Three properties, each pinned by the failure it prevents:
//!
//! 1. **A run has a number.** A spawn is run 1; an admission moves `settled` → `running` *and*
//!    the generation inside one statement. Without it every resumed run wrote its result at
//!    revision 1 (a fixed number), so the dedupe key — the primary key — dropped the new outcome
//!    without a word and the record claimed the child settled twice with one result.
//! 2. **State and result are one write.** A settlement the store cannot complete must leave the
//!    row exactly as it was: "settled" with no result, or a result with the row still `running`,
//!    are both stories nobody can act on.
//! 3. **A legacy row is not fabricated into a safe one.** A store written before the generation
//!    column has rows at generation `0`; the store refuses to admit a new run from that number
//!    rather than guessing which revision the new outcome should take.

use std::path::{Path, PathBuf};

use pet_store::tasks::SettleOutcome;
use pet_store::{Store, StoreOptions, TaskChildRow, TaskResultRow};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-run-gen-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("root");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:gen",
        "instance:gen",
        1,
    ))
    .expect("store opens")
}

fn stamp() -> String {
    pet_kernel::time::now_rfc3339_millis()
}

/// One row, written the way a spawn leaves it.
fn spawn_row(store: &Store, task_id: &str, state: &str) {
    store
        .task_record_spawn(TaskChildRow {
            task_id: task_id.to_string(),
            parent_turn_id: "turn:gen".to_string(),
            parent_session_id: "session:parent".to_string(),
            child_session_id: format!("session:parent::{task_id}"),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 2,
            state: state.to_string(),
            created_at: stamp(),
            updated_at: stamp(),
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
            wall_clock_ms: None,
            tool_time_ms: None,
            detached: false,
            origin: Some("model_task_spawn".to_string()),
        })
        .expect("row written");
}

fn evaluator_spawn_row(binding: &pet_store::tasks::EvaluatorBinding) -> TaskChildRow {
    TaskChildRow {
        task_id: binding.task_id.clone(),
        parent_turn_id: binding.parent_turn_id.clone(),
        parent_session_id: "session:parent".into(),
        child_session_id: format!("session:child:{}", binding.task_id),
        workspace_mode: "read_only".into(),
        allowed_paths: Vec::new(),
        reserved_requests: 1,
        state: "running".into(),
        created_at: stamp(),
        updated_at: stamp(),
        role_id: Some("reviewer".into()),
        role_name: Some("Reviewer".into()),
        role_kind: Some("reviewer".into()),
        role_model_connection_id: None,
        role_model_id: None,
        model_provider: None,
        model_connection_id: None,
        model_id: None,
        model_protocol: None,
        config_revision: None,
        brief: None,
        exec_snapshot: None,
        wall_clock_ms: Some(60_000),
        tool_time_ms: Some(30_000),
        detached: false,
        origin: None,
    }
}

fn result_row(task_id: &str, generation: u64) -> TaskResultRow {
    TaskResultRow {
        task_id: task_id.to_string(),
        parent_turn_id: "turn:gen".to_string(),
        result_revision: generation,
        kind: "committed".to_string(),
        summary: format!("run {generation} finished"),
        result_ref: format!("task-result://{task_id}/{generation}"),
        artifact_refs: "[]".to_string(),
        verification_state: "unverified".to_string(),
        base_digest: String::new(),
        changed_paths: "[]".to_string(),
        requests_used: 1,
        recorded_at: stamp(),
        consumed_at: None,
        merge_committed_at: None,
        merge_claim_at: None,
    }
}

fn state_of(store: &Store, task_id: &str) -> String {
    store
        .task_children("turn:gen")
        .expect("rows")
        .into_iter()
        .find(|row| row.task_id == task_id)
        .expect("the row")
        .state
}

#[test]
fn evaluator_binding_accepts_one_matching_result_and_rejects_duplicates_and_stale_revisions() {
    let root = temp_root("evaluator-binding");
    let store = open(&root);
    let binding = pet_store::tasks::EvaluatorBinding {
        task_id: "task:evaluator".into(),
        parent_turn_id: "turn:gen".into(),
        goal_id: "goal:one".into(),
        goal_revision: 3,
        criterion_revision: 3,
        workspace_digest: "sha256:tree".into(),
        artifact_refs: vec!["sha256:artifact".into()],
    };
    store
        .task_record_evaluator_spawn(evaluator_spawn_row(&binding), binding.clone())
        .expect("binding persists");
    let verdict = pet_store::tasks::EvaluatorSettlement {
        task_id: binding.task_id.clone(),
        parent_turn_id: binding.parent_turn_id.clone(),
        goal_id: binding.goal_id.clone(),
        goal_revision: binding.goal_revision,
        criterion_revision: binding.criterion_revision,
        workspace_digest: binding.workspace_digest.clone(),
        artifact_refs: binding.artifact_refs.clone(),
        verdict: "done".into(),
        evidence_ref: "sha256:evidence".into(),
    };
    assert_eq!(
        store
            .task_settle_evaluator(verdict.clone())
            .expect("first result"),
        pet_store::tasks::EvaluatorSettleOutcome::Written
    );
    assert_eq!(
        store
            .task_settle_evaluator(verdict.clone())
            .expect("duplicate result"),
        pet_store::tasks::EvaluatorSettleOutcome::Duplicate
    );
    let mut stale = verdict;
    stale.goal_revision += 1;
    assert_eq!(
        store.task_settle_evaluator(stale).expect("stale result"),
        pet_store::tasks::EvaluatorSettleOutcome::Mismatch
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn evaluator_spawn_requires_a_read_only_reviewer_child() {
    let root = temp_root("evaluator-spawn-guard");
    let store = open(&root);
    let binding = pet_store::tasks::EvaluatorBinding {
        task_id: "task:evaluator-guard".into(),
        parent_turn_id: "turn:gen".into(),
        goal_id: "goal:one".into(),
        goal_revision: 3,
        criterion_revision: 3,
        workspace_digest: "sha256:tree".into(),
        artifact_refs: vec![],
    };
    let mut row = evaluator_spawn_row(&binding);
    row.workspace_mode = "isolated_write".into();
    assert!(
        store.task_record_evaluator_spawn(row, binding).is_err(),
        "an evaluator binding cannot be attached to a writable child"
    );
    assert!(store.task_children("turn:gen").expect("rows").is_empty());
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_unsettled_evaluator_is_retired_as_unknown_and_cannot_later_settle() {
    let root = temp_root("evaluator-recovery");
    let store = open(&root);
    let binding = pet_store::tasks::EvaluatorBinding {
        task_id: "task:evaluator-recovery".into(),
        parent_turn_id: "turn:gen".into(),
        goal_id: "goal:one".into(),
        goal_revision: 3,
        criterion_revision: 3,
        workspace_digest: "sha256:tree".into(),
        artifact_refs: vec!["sha256:artifact".into()],
    };
    store
        .task_record_evaluator_spawn(evaluator_spawn_row(&binding), binding.clone())
        .expect("binding persists");
    // Only the tasks the caller reconciled are retired. A task the caller does not name keeps
    // its binding: startup recovery must not void a review another harness is still running.
    let other = pet_store::tasks::EvaluatorBinding {
        task_id: "task:evaluator-other".into(),
        parent_turn_id: "turn:other".into(),
        goal_id: "goal:two".into(),
        goal_revision: 3,
        criterion_revision: 3,
        workspace_digest: "sha256:tree".into(),
        artifact_refs: vec![],
    };
    store
        .task_record_evaluator_spawn(evaluator_spawn_row(&other), other)
        .expect("the live binding persists");
    assert_eq!(
        store
            .task_retire_unsettled_evaluators_for(std::slice::from_ref(&binding.task_id), &stamp())
            .expect("recover"),
        1
    );
    let rows = store.task_evaluator_bindings("turn:gen").expect("read");
    assert_eq!(rows[0].state, "unknown");
    let untouched = store.task_evaluator_bindings("turn:other").expect("read");
    assert_eq!(
        untouched[0].state, "pending",
        "a binding the caller did not name is not this pass's to retire"
    );
    let late = pet_store::tasks::EvaluatorSettlement {
        task_id: binding.task_id,
        parent_turn_id: binding.parent_turn_id,
        goal_id: binding.goal_id,
        goal_revision: binding.goal_revision,
        criterion_revision: binding.criterion_revision,
        workspace_digest: binding.workspace_digest,
        artifact_refs: binding.artifact_refs,
        verdict: "done".into(),
        evidence_ref: "sha256:evidence".into(),
    };
    assert_eq!(
        store.task_settle_evaluator(late).expect("late answer"),
        pet_store::tasks::EvaluatorSettleOutcome::Mismatch
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_spawn_is_run_one_and_an_admission_moves_the_generation_by_one() {
    let root = temp_root("admission");
    let store = open(&root);
    spawn_row(&store, "task:admission", "settled");

    assert_eq!(
        store.task_generation("task:admission").expect("generation"),
        Some(1),
        "一次 spawn 就是第一次 run"
    );
    assert_eq!(
        store
            .task_begin_run("task:admission", 1, &stamp())
            .expect("admission runs"),
        Some(2),
        "admission 在同一条语句里把 generation 推到 2"
    );
    assert_eq!(state_of(&store, "task:admission"), "running");
    assert_eq!(
        store.task_generation("task:admission").expect("generation"),
        Some(2)
    );
    // The same generation cannot be admitted twice: the second attempt sees `running`, not
    // `settled`, and is answered "nothing was admitted".
    assert_eq!(
        store
            .task_begin_run("task:admission", 2, &stamp())
            .expect("admission runs"),
        None,
        "已经在跑的那一轮不能被再放行一次"
    );
    assert_eq!(
        store
            .task_begin_run("task:admission", 9, &stamp())
            .expect("admission runs"),
        None,
        "generation 对不上就是没放行，不许'照旧成功'"
    );
}

#[test]
fn a_settlement_at_a_stale_generation_writes_nothing() {
    let root = temp_root("stale-settle");
    let store = open(&root);
    spawn_row(&store, "task:stale", "running");

    let outcome = store
        .task_settle_run(
            "task:stale",
            7,
            "settled",
            result_row("task:stale", 7),
            &stamp(),
        )
        .expect("the store answers");
    assert_eq!(
        outcome,
        SettleOutcome::Conflict,
        "generation 对不上的一次结算只能是冲突"
    );
    assert_eq!(
        state_of(&store, "task:stale"),
        "running",
        "冲突不能把行留在'已收口'"
    );
    assert!(
        store.task_results("turn:gen").expect("results").is_empty(),
        "冲突也不许写出结果"
    );
}

/// The failure this test pins: the state write used to land, the result insert was then swallowed
/// by `INSERT OR IGNORE` — or the reverse. Either half alone is a record nobody can believe.
#[test]
fn a_settlement_whose_result_cannot_be_written_leaves_the_row_alone() {
    let root = temp_root("half-settle");
    let store = open(&root);
    spawn_row(&store, "task:half", "running");
    // The revision this settlement would write already exists: a real collision, not a duplicate
    // delivery. It stands in for any failure of the result half.
    store
        .task_record_result(result_row("task:half", 1))
        .expect("the first delivery");

    let outcome = store.task_settle_run(
        "task:half",
        1,
        "settled",
        result_row("task:half", 1),
        &stamp(),
    );
    assert!(
        outcome.is_err(),
        "结果写不进去就必须报错，不能静默'成功'：{outcome:?}"
    );
    assert_eq!(
        state_of(&store, "task:half"),
        "running",
        "同一个事务：结果没写成，状态也不许动"
    );
    let rows = store.task_results("turn:gen").expect("results");
    assert_eq!(rows.len(), 1, "只留下原来那一条：{rows:?}");
}

#[test]
fn a_settlement_that_fits_writes_the_state_and_its_result_together() {
    let root = temp_root("settle");
    let store = open(&root);
    spawn_row(&store, "task:ok", "running");
    let outcome = store
        .task_settle_run("task:ok", 1, "settled", result_row("task:ok", 1), &stamp())
        .expect("the store answers");
    assert_eq!(outcome, SettleOutcome::Written);
    assert_eq!(state_of(&store, "task:ok"), "settled");
    let rows = store.task_results("turn:gen").expect("results");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0].result_revision, 1);
}

/// A row written before the generation column reads `0`, and nothing fabricates a run for it: a
/// new run would have to write at revision 1 — the revision the old build already used — so the
/// store refuses the admission instead of guessing.
#[test]
fn a_row_without_a_provable_run_is_never_admitted_again() {
    let root = temp_root("legacy");
    let store = open(&root);
    spawn_row(&store, "task:legacy", "settled");
    let database = pet_store::schema::db_path(&root.join("store"));
    {
        // What an older build left: same row, no generation.
        let raw = rusqlite::Connection::open(&database).expect("raw");
        raw.execute(
            "UPDATE task_children SET run_generation = 0 WHERE task_id = 'task:legacy'",
            [],
        )
        .expect("legacy row");
    }
    assert_eq!(
        store.task_generation("task:legacy").expect("generation"),
        Some(0),
        "0 就是'说不清是哪一轮'"
    );
    assert_eq!(
        store
            .task_begin_run("task:legacy", 0, &stamp())
            .expect("admission runs"),
        None,
        "没有可证明的 run 就不许伪造一次安全的 resume"
    );
    assert_eq!(state_of(&store, "task:legacy"), "settled", "行一个字没动");
    let _ = std::fs::remove_dir_all(&root);
}

/// A resume that waits for a slot owns its generation before it waits, and admission is
/// guarded by that number: a stale admission cannot move a newer run.
#[test]
fn a_queued_run_owns_its_generation_before_it_waits() {
    let root = temp_root("queued-generation");
    let store = open(&root);
    spawn_row(&store, "task:queued-gen", "settled");

    assert_eq!(
        store
            .task_begin_run_queued("task:queued-gen", 1, &stamp())
            .expect("admission runs"),
        Some(2),
        "settled -> queued moves the generation forward"
    );
    assert_eq!(state_of(&store, "task:queued-gen"), "queued");

    assert!(
        !store
            .task_set_state_at_generation("task:queued-gen", 1, "running", &stamp())
            .expect("guarded move"),
        "a stale admission must not move the newer generation"
    );
    assert!(
        store
            .task_set_state_at_generation("task:queued-gen", 2, "running", &stamp())
            .expect("guarded move"),
        "the generation the queue owns is the one admission may start"
    );
    assert_eq!(state_of(&store, "task:queued-gen"), "running");

    assert_eq!(
        store
            .task_settle_run(
                "task:queued-gen",
                2,
                "settled",
                result_row("task:queued-gen", 2),
                &stamp()
            )
            .expect("settle"),
        SettleOutcome::Written,
        "the queued run settles at its own revision"
    );
    assert_eq!(state_of(&store, "task:queued-gen"), "settled");
}

/// An old store without the `origin` column keeps its rows; reopening adds the column and the
/// old row reads `None` (unknown), never a guessed source.
#[test]
fn an_old_store_adds_origin_and_old_rows_read_unknown() {
    let root = temp_root("origin-migration");
    let store = open(&root);
    spawn_row(&store, "task:old-origin", "settled");
    {
        let rows = store.task_children("turn:gen").expect("rows");
        assert_eq!(rows[0].origin.as_deref(), Some("model_task_spawn"));
    }
    let database = pet_store::schema::db_path(&root.join("store"));
    {
        let raw = rusqlite::Connection::open(&database).expect("raw");
        raw.execute_batch("ALTER TABLE task_children DROP COLUMN origin")
            .expect("shape of an older build");
    }
    drop(store);
    let reopened = open(&root);
    let rows = reopened.task_children("turn:gen").expect("rows");
    assert_eq!(rows.len(), 1, "the old row is preserved");
    assert_eq!(
        rows[0].origin, None,
        "a row written before origin existed is unknown, not guessed"
    );
}
