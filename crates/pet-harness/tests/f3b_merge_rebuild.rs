//! F3B Task C3：merge 提案可重建（设计 §14.4）。
//!
//! 这一份钉的是"冻结提案只在内存里"那条缺陷的另一半：
//!
//! * `planDigest` 是**纯函数输入**的摘要（taskId / resultRevision / baseDigest / changedPaths /
//!   parentChanges），所以在父回合状态被回收、进程重启之后，同一份提案仍然能被**重算**出来，
//!   同一个 digest 仍然能被提交；
//! * 父文件在子任务开始之后被改过 ⇒ 明确「要重新审阅 / recheck」，不静默合并；
//! * F0 的规矩一条不少：冲突保留父字节、原子发布、失败回滚、claims 只取一次、recheck。
//!
//! 没有实现细节被固定下来：这里断言的是"同一个 digest 还能用""父字节没被覆盖""回滚之后文件
//! 回到原样"这类**事实**，不是内部结构。

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::Mutex;

use pet_harness::tasks::{
    ChangedPath, ChildRunContext, ChildRunOutcome, ChildRunner, ParentScope, ResultKind,
    SpawnRequest, TaskBudget, TaskConfig, TaskService, VerificationState, WorkspaceMode,
};
use pet_kernel::ports::BoxFut;
use pet_kernel::{CancelToken, Identity};
use pet_store::{Store, StoreOptions};

// ---------------------------------------------------------------------------
// fixture
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-f3b-c3-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:f3b",
        "instance:f3b",
        1,
    ))
    .expect("store opens")
}

/// A child that writes the files it was told to write into **its own** snapshot and reports them.
struct FileWriter {
    files: Vec<(String, String)>,
    seen_workspace: Arc<Mutex<Vec<PathBuf>>>,
}

impl FileWriter {
    fn new(files: &[(&str, &str)]) -> Arc<FileWriter> {
        Arc::new(FileWriter {
            files: files
                .iter()
                .map(|(path, text)| (path.to_string(), text.to_string()))
                .collect(),
            seen_workspace: Arc::new(Mutex::new(Vec::new())),
        })
    }
}

impl ChildRunner for FileWriter {
    fn run(&self, ctx: ChildRunContext, _: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            self.seen_workspace
                .lock()
                .expect("seen")
                .push(ctx.workspace_root.clone());
            let mut changed = Vec::new();
            for (path, text) in &self.files {
                let destination = ctx.workspace_root.join(path);
                if let Some(parent) = destination.parent() {
                    let _ = std::fs::create_dir_all(parent);
                }
                std::fs::write(&destination, text.as_bytes()).expect("child write");
                // A file that did not exist in the child's base is an **addition**: the
                // changed-path type spells the two cases differently, and a merge that called
                // an addition a modification would claim bytes it never had.
                let after_sha = pet_kernel::canonical::sha256_digest(text.as_bytes());
                changed.push(match ctx.base.get(path).cloned() {
                    Some(before_sha) => ChangedPath::modified(path.clone(), before_sha, after_sha),
                    None => ChangedPath::added(path.clone(), after_sha),
                });
            }
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: "wrote the files it was given".to_string(),
                changed_paths: changed,
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

fn service_with(
    root: &Path,
    store: &Store,
    workspace: &Path,
    files: &[(&str, &str)],
) -> (Arc<TaskService>, Arc<FileWriter>) {
    let writer = FileWriter::new(files);
    let runner: Arc<dyn ChildRunner> = {
        // The service asks the runner which workspace it works in (F3B C3), so the fixture
        // answers with the same directory the scope names.
        struct Rooted(Arc<FileWriter>, PathBuf);
        impl ChildRunner for Rooted {
            fn run(
                &self,
                ctx: ChildRunContext,
                cancel: CancelToken,
            ) -> BoxFut<'_, ChildRunOutcome> {
                self.0.run(ctx, cancel)
            }
            fn workspace_root(&self) -> Option<PathBuf> {
                Some(self.1.clone())
            }
        }
        Arc::new(Rooted(Arc::clone(&writer), workspace.to_path_buf()))
    };
    let service =
        TaskService::new(TaskConfig::new(2), runner, root.join("tasks")).with_store(store.clone());
    (service, writer)
}

fn identity_for(turn: &str) -> Identity {
    Identity::new(
        "profile:f3b",
        "instance:f3b",
        1,
        "backend:local-harness",
        "session:parent",
        "branch:parent",
    )
    .with_turn(turn)
}

async fn spawn_and_settle(service: &Arc<TaskService>, turn: &str, workspace: &Path) {
    let parent = ParentScope::turn(turn, "session:parent", workspace, 24);
    service
        .spawn(
            &parent,
            SpawnRequest {
                task: "write it".to_string(),
                workspace_mode: WorkspaceMode::IsolatedWrite,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: None,
                detach: false,
            },
        )
        .await
        .expect("spawn");
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    while service
        .list(turn)
        .iter()
        .any(|child| !child.phase.is_terminal())
    {
        assert!(
            std::time::Instant::now() < deadline,
            "the child never settled"
        );
        tokio::time::sleep(std::time::Duration::from_millis(2)).await;
    }
}

// ---------------------------------------------------------------------------
// ① 父状态被回收之后，同一个 digest 仍然能提交
// ---------------------------------------------------------------------------

/// One durable result row, for the store-level ledger tests.
fn seed_result_row(store: &Store, turn: &str, task_id: &str, revision: u64, path: &str) {
    store
        .task_record_result(pet_store::TaskResultRow {
            task_id: task_id.to_string(),
            parent_turn_id: turn.to_string(),
            result_revision: revision,
            kind: "committed".to_string(),
            summary: "seeded".to_string(),
            result_ref: format!("blob:{task_id}-{revision}"),
            artifact_refs: "[]".to_string(),
            verification_state: "unverified".to_string(),
            base_digest: "sha256:base".to_string(),
            changed_paths: serde_json::json!([{"path": path, "kind": "modified"}]).to_string(),
            requests_used: 1,
            recorded_at: "2026-11-22T00:00:01.000Z".to_string(),
            consumed_at: None,
            merge_committed_at: None,
            merge_claim_at: None,
        })
        .expect("result recorded");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_plan_prepared_before_the_turn_ended_can_still_be_committed() {
    let root = temp_root("reclaimed");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:c3", &workspace).await;
    let identity = identity_for("turn:c3");

    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("there is work to merge");
    // The turn ends: `end_turn` reclaims the state exactly as it does after a delivery.
    let end = service.end_turn("turn:c3");
    assert!(!end.kept, "nothing is still running: {end:?}");

    // The same proposal is still answerable, and with the same digest — it is a pure function
    // of the inputs, so remembering it was never what made it true.
    let rebuilt = service
        .merge_proposal(&identity, &plan.digest)
        .expect("the proposal is rebuilt from the durable rows");
    assert_eq!(rebuilt.digest, plan.digest, "same inputs, same digest");
    let outcome = service.commit_merge(&identity, &plan.digest);
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("same.txt")).unwrap(),
        "agreed"
    );
    // Consumed once: the durable claim is what says so, and it survives the reclaimed state.
    assert!(
        service
            .prepare_merge(&identity)
            .await
            .expect("prepare runs")
            .is_none(),
        "the same result revision cannot be merged twice"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_restarted_service_rebuilds_the_same_digest_and_commits() {
    let root = temp_root("restart");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let digest = {
        let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
        spawn_and_settle(&service, "turn:restart", &workspace).await;
        let identity = identity_for("turn:restart");
        service
            .prepare_merge(&identity)
            .await
            .expect("prepare runs")
            .expect("work to merge")
            .digest
    };

    // A new process: new service, same store, same workspace. Nothing of the old plan exists.
    let (restarted, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    let identity = identity_for("turn:restart");
    restarted.reconcile_after_restart();
    let proposal = restarted
        .merge_proposal(&identity, &digest)
        .expect("the plan is rebuilt after a restart");
    assert_eq!(proposal.digest, digest);
    let outcome = restarted.commit_merge(&identity, &digest);
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("same.txt")).unwrap(),
        "agreed"
    );
}

// ---------------------------------------------------------------------------
// ② 父文件在子任务开始之后被改过 ⇒ 明确 recheck，不静默合并
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_parent_that_moved_after_the_child_started_must_be_rechecked() {
    let root = temp_root("parent-moved");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:moved", &workspace).await;
    let identity = identity_for("turn:moved");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    // The parent edits the same file after the child started.
    std::fs::write(workspace.join("same.txt"), "parent newer").unwrap();
    // Force the reclaim path so the rebuilt rules are the ones under test.
    let _ = service.end_turn("turn:moved");

    // The parent's change is one of the plan's inputs, so the recomputation is a *different*
    // proposal — and the answer says exactly that instead of merging over the newer bytes.
    let error = service
        .merge_proposal(&identity, &plan.digest)
        .expect_err("a moved parent makes the old proposal unrebuildable");
    assert!(
        error.contains("recheck"),
        "the error has to ask for a recheck: {error}"
    );
    let recheck = service
        .recheck_merge(&identity, &plan.digest)
        .expect_err("recheck refuses a moved parent");
    assert!(
        recheck.contains("recheck") || recheck.contains("parent changed"),
        "recheck has to explain itself: {recheck}"
    );
    let outcome = service.commit_merge(&identity, &plan.digest);
    assert_ne!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "a moved parent must not be merged over: {:?}",
        outcome.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("same.txt")).unwrap(),
        "parent newer",
        "the parent's bytes are kept for review"
    );
}

// ---------------------------------------------------------------------------
// ③ 多文件 + claims 只取一次
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_multi_file_rebuilt_plan_is_committed_and_claimed_once() {
    let root = temp_root("multi");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "a base").unwrap();
    std::fs::write(workspace.join("b.txt"), "b base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(
        &root,
        &store,
        &workspace,
        &[("a.txt", "a agreed"), ("b.txt", "b agreed")],
    );
    spawn_and_settle(&service, "turn:multi", &workspace).await;
    let identity = identity_for("turn:multi");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:multi");
    let first = service.commit_merge(&identity, &plan.digest);
    assert_eq!(
        first.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?}",
        first.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "a agreed"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("b.txt")).unwrap(),
        "b agreed"
    );
    let second = service.commit_merge(&identity, &plan.digest);
    assert_ne!(
        second.outcome,
        pet_kernel::Outcome::Succeeded,
        "a consumed result must not be claimed twice: {:?}",
        second.summary
    );
}

// ---------------------------------------------------------------------------
// ④ 失败回滚（重建路径走的是同一套原语）
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_rebuilt_commit_that_fails_puts_back_what_it_already_wrote() {
    let root = temp_root("rollback");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "a base").unwrap();
    std::fs::write(workspace.join("b.txt"), "b base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(
        &root,
        &store,
        &workspace,
        &[("a.txt", "a agreed"), ("b.txt", "b agreed")],
    );
    spawn_and_settle(&service, "turn:rollback", &workspace).await;
    let identity = identity_for("turn:rollback");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:rollback");
    // Make the second file un-writable so the commit fails after the first one landed. A
    // read-only file cannot be replaced by the atomic publish, which is a plain I/O failure
    // and not something the merge can talk itself out of.
    let second = workspace.join("b.txt");
    let mut permissions = std::fs::metadata(&second).expect("metadata").permissions();
    permissions.set_readonly(true);
    std::fs::set_permissions(&second, permissions).expect("read-only");

    let outcome = service.commit_merge(&identity, &plan.digest);
    #[allow(clippy::permissions_set_readonly_false)]
    {
        let mut restore = std::fs::metadata(&second).expect("metadata").permissions();
        restore.set_readonly(false);
        std::fs::set_permissions(&second, restore).expect("writable again");
    }

    assert_ne!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?}",
        outcome.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "a base",
        "the file that was already written has to come back: {:?}",
        outcome.summary
    );
    assert_eq!(
        std::fs::read_to_string(&second).unwrap(),
        "b base",
        "the file the commit could not write is untouched"
    );
}

// ---------------------------------------------------------------------------
// ⑤ 无法重建要真实错误，不静默
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_missing_result_is_a_real_error_not_an_empty_proposal() {
    let root = temp_root("missing");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:missing", &workspace).await;
    let identity = identity_for("turn:missing");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:missing");
    // The durable half is gone (a corrupted or pruned row): rebuilding has to say so.
    {
        let database = root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open store");
        connection
            .execute(
                "DELETE FROM task_results WHERE parent_turn_id = 'turn:missing'",
                [],
            )
            .expect("delete results");
    }
    let error = service
        .merge_proposal(&identity, &plan.digest)
        .expect_err("a proposal with no inputs must not be answered as if it existed");
    assert!(
        error.contains("no frozen merge plan") || error.contains("cannot"),
        "the error has to say the proposal cannot be built: {error}"
    );
    let outcome = service.commit_merge(&identity, &plan.digest);
    assert_ne!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?}",
        outcome.summary
    );
}

// ---------------------------------------------------------------------------
// ⑥ 复审 Important：Merged 事件在重建提交之后仍然存在（一次且仅一次）
// ---------------------------------------------------------------------------

/// Every `Merged` event of one turn, as `(taskId, revision, note)`.
fn merged_events(service: &Arc<TaskService>, turn: &str) -> Vec<(String, u64, String)> {
    service
        .events(turn)
        .into_iter()
        .filter(|event| event.kind == pet_harness::tasks::TaskEventKind::Merged)
        .map(|event| {
            (
                event.task_id,
                event.result_revision,
                event.note.unwrap_or_default(),
            )
        })
        .collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_rebuilt_commit_leaves_exactly_one_merged_event_per_input() {
    use pet_harness::tasks::fold::ParentPhase;

    let root = temp_root("events-rebuilt");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "a base").unwrap();
    std::fs::write(workspace.join("b.txt"), "b base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(
        &root,
        &store,
        &workspace,
        &[("a.txt", "a agreed"), ("b.txt", "b agreed")],
    );
    spawn_and_settle(&service, "turn:events", &workspace).await;
    let identity = identity_for("turn:events");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    // Reclaim the parent state first: the merge now goes through the rebuilt path, which is the
    // one that used to leave only `consumed_at` behind.
    let _ = service.end_turn("turn:events");
    assert!(
        merged_events(&service, "turn:events").is_empty(),
        "preparing writes nothing: no merge line before the commit"
    );
    let outcome = service.commit_merge(&identity, &plan.digest);
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?}",
        outcome.summary
    );

    let merged = merged_events(&service, "turn:events");
    assert_eq!(merged.len(), 1, "one result, one merge line: {merged:?}");
    let (task_id, revision, note) = &merged[0];
    assert!(revision >= &1, "{merged:?}");
    assert!(
        note.contains("merged into the parent tree"),
        "the line has to say what happened: {note}"
    );
    assert!(
        note.contains("a.txt") && note.contains("b.txt"),
        "the line names the paths from the result's own changed paths: {note}"
    );

    // The fold sees the same single line.
    let fold = service.fold_parent("turn:events", ParentPhase::Terminal);
    assert_eq!(
        fold.merged(),
        &[(task_id.clone(), *revision)],
        "the fold projects the same merge"
    );
    // Reading twice does not duplicate.
    assert_eq!(merged_events(&service, "turn:events").len(), 1);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_in_memory_path_does_not_double_the_merge_line() {
    let root = temp_root("events-memory");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:memory", &workspace).await;
    let identity = identity_for("turn:memory");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    // No reclaim: this is the original in-memory path.
    let outcome = service.commit_merge(&identity, &plan.digest);
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?}",
        outcome.summary
    );
    let merged = merged_events(&service, "turn:memory");
    assert_eq!(
        merged.len(),
        1,
        "the in-memory event and the derived one are one fact, not two: {merged:?}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_refused_or_failed_commit_leaves_no_merge_line() {
    let root = temp_root("events-none");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "a base").unwrap();
    std::fs::write(workspace.join("b.txt"), "b base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(
        &root,
        &store,
        &workspace,
        &[("a.txt", "a agreed"), ("b.txt", "b agreed")],
    );
    spawn_and_settle(&service, "turn:none", &workspace).await;
    let identity = identity_for("turn:none");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:none");

    // A failure: the second file cannot be published, so the commit rolls back.
    let second = workspace.join("b.txt");
    let mut read_only = std::fs::metadata(&second).expect("metadata").permissions();
    read_only.set_readonly(true);
    std::fs::set_permissions(&second, read_only).expect("read-only");
    let failed = service.commit_merge(&identity, &plan.digest);
    #[allow(clippy::permissions_set_readonly_false)]
    {
        let mut restore = std::fs::metadata(&second).expect("metadata").permissions();
        restore.set_readonly(false);
        std::fs::set_permissions(&second, restore).expect("writable");
    }
    assert_ne!(failed.outcome, pet_kernel::Outcome::Succeeded);
    assert!(
        merged_events(&service, "turn:none").is_empty(),
        "a rolled-back commit merged nothing and must claim nothing"
    );

    // A refusal: the parent moved, so the plan is stale.
    std::fs::write(workspace.join("a.txt"), "parent newer").unwrap();
    let refused = service.commit_merge(&identity, &plan.digest);
    assert_ne!(refused.outcome, pet_kernel::Outcome::Succeeded);
    assert!(merged_events(&service, "turn:none").is_empty());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_legacy_consumed_row_explains_itself_instead_of_inventing_paths() {
    let root = temp_root("events-legacy");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:legacy", &workspace).await;
    let identity = identity_for("turn:legacy");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:legacy");
    assert_eq!(
        service.commit_merge(&identity, &plan.digest).outcome,
        pet_kernel::Outcome::Succeeded
    );
    // A row written before `changed_paths` carried anything usable: the merge line must still
    // appear, and it must say the paths were not recorded rather than making them up.
    {
        let database = root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open store");
        connection
            .execute(
                "UPDATE task_results SET changed_paths = '' WHERE parent_turn_id = 'turn:legacy'",
                [],
            )
            .expect("blank the paths");
    }
    let merged = merged_events(&service, "turn:legacy");
    assert_eq!(merged.len(), 1, "{merged:?}");
    assert!(
        merged[0].2.contains("no changed paths"),
        "the line explains the gap: {}",
        merged[0].2
    );
    assert!(
        !merged[0].2.contains("same.txt"),
        "it must not invent a path it does not have: {}",
        merged[0].2
    );
}

// ---------------------------------------------------------------------------
// ⑦ 复审第二轮：成功凭据（merge_committed_at）才是 Merged 事实
// ---------------------------------------------------------------------------

/// A claim with no merge behind it must not read as a merge.
///
/// This is the residue the second review named: a commit that rolled the files back but whose
/// claim release failed leaves `consumed_at` set, and deriving history from that would report a
/// merge that never happened.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_residual_claim_without_the_success_credential_forges_no_merge_line() {
    use pet_harness::tasks::fold::ParentPhase;

    let root = temp_root("credential-residue");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:residue", &workspace).await;
    let identity = identity_for("turn:residue");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:residue");
    assert_eq!(
        service.commit_merge(&identity, &plan.digest).outcome,
        pet_kernel::Outcome::Succeeded
    );
    assert_eq!(merged_events(&service, "turn:residue").len(), 1);

    // Simulate the residue: the claim stays, the success credential does not. (This is what a
    // rolled-back commit with a failed claim release leaves behind.)
    {
        let database = root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open store");
        connection
            .execute(
                "UPDATE task_results SET merge_committed_at = NULL \
                 WHERE parent_turn_id = 'turn:residue' AND consumed_at IS NOT NULL",
                [],
            )
            .expect("clear the credential");
        let still_claimed: i64 = connection
            .query_row(
                "SELECT COUNT(*) FROM task_results \
                 WHERE parent_turn_id = 'turn:residue' AND consumed_at IS NOT NULL",
                [],
                |row| row.get(0),
            )
            .expect("count");
        assert_eq!(still_claimed, 1, "the fixture has to keep the claim");
    }
    assert!(
        merged_events(&service, "turn:residue").is_empty(),
        "a claim is not a merge: {:?}",
        merged_events(&service, "turn:residue")
    );
    let fold = service.fold_parent("turn:residue", ParentPhase::Terminal);
    assert!(
        fold.merged().is_empty(),
        "the fold must not report a merge either: {:?}",
        fold.merged()
    );
}

/// A commit that cannot record the success credential is not a success.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_commit_that_cannot_record_its_success_is_not_reported_as_one() {
    let root = temp_root("credential-missing");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:nocred", &workspace).await;
    let identity = identity_for("turn:nocred");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:nocred");
    // The store cannot record the credential: the column the commit writes is gone. This is a
    // store fault, not a merge, and the tool must say so instead of succeeding.
    {
        let database = root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open store");
        connection
            .execute_batch("ALTER TABLE task_results DROP COLUMN merge_committed_at")
            .expect("drop the credential column");
    }
    let outcome = service.commit_merge(&identity, &plan.digest);
    assert_ne!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "a merge whose success could not be recorded is not a merge: {:#?}",
        outcome.details
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("same.txt")).unwrap(),
        "base",
        "the rolled-back commit must not leave the merged bytes behind"
    );
    assert!(
        merged_events(&service, "turn:nocred").is_empty(),
        "nothing was recorded, so nothing may be reported"
    );
}

/// A row written before the credential existed is not guessed at, and the column is added on
/// the next open (migration), so an old store keeps working.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_old_store_migrates_the_credential_column_and_derives_nothing_from_old_rows() {
    let root = temp_root("credential-migrate");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:migrate", &workspace).await;
    let identity = identity_for("turn:migrate");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:migrate");
    assert_eq!(
        service.commit_merge(&identity, &plan.digest).outcome,
        pet_kernel::Outcome::Succeeded
    );
    // Rewrite the store into the shape of an older build: the credential column is gone and the
    // claim is still there.
    {
        let database = root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open store");
        connection
            .execute_batch("ALTER TABLE task_results DROP COLUMN merge_committed_at")
            .expect("drop the credential column");
    }
    drop(service);
    drop(store);
    // Reopening runs `ensure_schema`, which adds the column back: the old rows read NULL.
    let reopened = open_store(&root);
    let rows = reopened
        .task_results("turn:migrate")
        .expect("results are readable after the migration");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert!(
        rows[0].consumed_at.is_some(),
        "the old claim is preserved as it was"
    );
    assert!(
        rows[0].merge_committed_at.is_none(),
        "no success credential is invented for an old row"
    );
    let (service, _writer) = service_with(&root, &reopened, &workspace, &[("same.txt", "agreed")]);
    assert!(
        merged_events(&service, "turn:migrate").is_empty(),
        "an old row without the credential contributes no merge line"
    );
}

// ---------------------------------------------------------------------------
// ⑧ 事务化账本：claim / 成功凭据 / 释放都是**组事务**
// ---------------------------------------------------------------------------

/// Two results, one of them already merged: the claim transaction takes **none** of them.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_claim_transaction_is_all_or_nothing() {
    use pet_store::tasks::MergeEntry;

    let root = temp_root("tx-claim");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:tx", &workspace).await;
    // Two results for one merge batch, both unclaimed.
    let first = "task:tx-a";
    let second = "task:tx-b";
    for (task, revision) in [(first, 1u64), (second, 1u64)] {
        seed_result_row(&store, "turn:tx", task, revision, "same.txt");
    }
    // The second one is already merged — the batch cannot be claimed, and must not half-claim.
    {
        let database = root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open store");
        connection
            .execute(
                "UPDATE task_results SET consumed_at = '2026-11-22T00:00:00.000Z', \
                 merge_committed_at = '2026-11-22T00:00:00.000Z' \
                 WHERE task_id = ?1 AND result_revision = 1",
                rusqlite::params![second],
            )
            .expect("pre-merge the second result");
    }
    let error = store
        .claim_merge_results(
            &[MergeEntry::new(first, 1), MergeEntry::new(second, 1)],
            "2026-11-22T01:00:00.000Z",
        )
        .expect_err("the batch cannot be claimed");
    assert!(
        error.to_string().contains("already merged"),
        "the refusal names the reason: {error}"
    );
    let rows = store.task_results("turn:tx").expect("results");
    let claimed: Vec<&str> = rows
        .iter()
        .filter(|row| row.consumed_at.is_some())
        .map(|row| row.task_id.as_str())
        .collect();
    assert_eq!(
        claimed,
        vec![second],
        "only the row that was already merged carries a claim: {rows:?}"
    );
}

/// A result claimed without a success credential is not a merge: the retry adopts the claim.
///
/// This is the residue an `OutcomeUnknown` leaves — the batch was claimed, the files were never
/// written (or were rolled back), the credential was never recorded. The retry has to be able to
/// take that claim over instead of being blocked by it as "already merged".
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_residual_claim_without_the_credential_can_be_retried_and_succeeds() {
    use pet_store::tasks::MergeEntry;

    let root = temp_root("tx-retry");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:retry", &workspace).await;
    let identity = identity_for("turn:retry");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:retry");
    // The residue: claimed, nothing written, no credential.
    let entries: Vec<MergeEntry> = store
        .task_results("turn:retry")
        .expect("results")
        .into_iter()
        .map(|row| MergeEntry::new(row.task_id, row.result_revision))
        .collect();
    store
        .claim_merge_results(&entries, "2026-11-22T00:30:00.000Z")
        .expect("the failed commit's claim is left behind");
    let rows = store.task_results("turn:retry").expect("results");
    assert!(rows[0].consumed_at.is_some() && rows[0].merge_committed_at.is_none());
    assert_eq!(
        std::fs::read_to_string(workspace.join("same.txt")).unwrap(),
        "base",
        "the failed commit never wrote the file"
    );
    assert!(
        merged_events(&service, "turn:retry").is_empty(),
        "no forged line"
    );

    // The retry adopts the residual claim and finishes the job.
    let retried = service.commit_merge(&identity, &plan.digest);
    assert_eq!(
        retried.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?} {:#?}",
        retried.summary,
        retried.details
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("same.txt")).unwrap(),
        "agreed"
    );
    let merged = merged_events(&service, "turn:retry");
    assert_eq!(merged.len(), 1, "the retry records one merge: {merged:?}");
    let rows = store.task_results("turn:retry").expect("results");
    assert!(
        rows[0].consumed_at.is_some() && rows[0].merge_committed_at.is_some(),
        "claim and credential are both there after the retry: {rows:?}"
    );
}

/// Releasing a failed batch never touches a result that really was merged.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn releasing_a_failed_batch_leaves_merged_results_alone() {
    use pet_store::tasks::MergeEntry;

    let root = temp_root("tx-release");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:release", &workspace).await;
    let identity = identity_for("turn:release");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:release");
    assert_eq!(
        service.commit_merge(&identity, &plan.digest).outcome,
        pet_kernel::Outcome::Succeeded
    );
    let merged_task = store
        .task_results("turn:release")
        .expect("results")
        .into_iter()
        .find(|row| row.merge_committed_at.is_some())
        .expect("the merged row")
        .task_id;
    // A later failure of some other batch names this entry too; the release must skip it.
    store
        .release_merge_results(&[MergeEntry::new(merged_task.clone(), 1)])
        .expect("release runs");
    let rows = store.task_results("turn:release").expect("results");
    let row = rows
        .iter()
        .find(|row| row.task_id == merged_task)
        .expect("row");
    assert!(
        row.consumed_at.is_some() && row.merge_committed_at.is_some(),
        "a merged result is never un-claimed by a failure elsewhere: {row:?}"
    );
    assert_eq!(merged_events(&service, "turn:release").len(), 1);
}

// ---------------------------------------------------------------------------
// ⑨ 旧库兼容：升级前的 claim 不是本版的 claim，一律不接管、不重建
// ---------------------------------------------------------------------------

/// A row claimed by an **older build** (`consumed_at`, no generation) may already be in the
/// parent's tree. It is not rebuilt, not adopted, and gets no new success credential.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_legacy_claim_is_never_rebuilt_or_adopted() {
    use pet_store::tasks::MergeEntry;

    let root = temp_root("legacy-claim");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:legacy-claim", &workspace).await;
    let identity = identity_for("turn:legacy-claim");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:legacy-claim");
    // The upgrade shape: the claim is there, its generation is not (a row written before the
    // column existed), and no success credential was ever recorded.
    {
        let database = root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open store");
        connection
            .execute(
                "UPDATE task_results SET consumed_at = '2026-11-01T00:00:00.000Z', \
                 merge_claim_at = NULL, merge_committed_at = NULL \
                 WHERE parent_turn_id = 'turn:legacy-claim'",
                [],
            )
            .expect("downgrade the row");
    }

    // Not rebuildable: the plan cannot be reconstructed from a claim whose outcome is unknown.
    let proposal = service.merge_proposal(&identity, &plan.digest);
    assert!(
        proposal.is_err(),
        "a legacy claim must not be rebuilt into a proposal: {proposal:?}"
    );
    // Not adopted either: the claim transaction refuses, and the row is left exactly as it was.
    let entries: Vec<MergeEntry> = store
        .task_results("turn:legacy-claim")
        .expect("results")
        .into_iter()
        .map(|row| MergeEntry::new(row.task_id, row.result_revision))
        .collect();
    let refused = store.claim_merge_results(&entries, "2026-11-22T09:00:00.000Z");
    assert!(
        refused
            .as_ref()
            .is_err_and(|error| error.to_string().contains("older build")),
        "the refusal has to name the generation gap: {refused:?}"
    );
    let row = &store.task_results("turn:legacy-claim").expect("results")[0];
    assert_eq!(
        row.consumed_at.as_deref(),
        Some("2026-11-01T00:00:00.000Z"),
        "the legacy claim keeps its own timestamp"
    );
    assert!(
        row.merge_claim_at.is_none() && row.merge_committed_at.is_none(),
        "no new generation and no success credential may be invented: {row:?}"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("same.txt")).unwrap(),
        "base",
        "nothing was merged into the tree"
    );
    assert!(
        merged_events(&service, "turn:legacy-claim").is_empty(),
        "no history is derived for a legacy claim"
    );
    let outcome = service.commit_merge(&identity, &plan.digest);
    assert_ne!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "a legacy claim is never a merge: {outcome:?}"
    );
}

/// A claim this build took writes the generation alongside it; that is what makes a later
/// residual claim retryable and a legacy one distinguishable.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_new_claim_records_its_generation_and_a_residual_one_is_still_retryable() {
    use pet_store::tasks::MergeEntry;

    let root = temp_root("legacy-new");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let store = open_store(&root);
    let (service, _writer) = service_with(&root, &store, &workspace, &[("same.txt", "agreed")]);
    spawn_and_settle(&service, "turn:new", &workspace).await;
    let identity = identity_for("turn:new");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn("turn:new");
    let entries: Vec<MergeEntry> = store
        .task_results("turn:new")
        .expect("results")
        .into_iter()
        .map(|row| MergeEntry::new(row.task_id, row.result_revision))
        .collect();
    store
        .claim_merge_results(&entries, "2026-11-22T03:00:00.000Z")
        .expect("the batch is claimable");
    let row = &store.task_results("turn:new").expect("results")[0];
    assert_eq!(
        row.merge_claim_at.as_deref(),
        Some("2026-11-22T03:00:00.000Z"),
        "this build's claim carries its generation: {row:?}"
    );
    assert!(row.merge_committed_at.is_none(), "a claim is not a merge");

    // The retry takes the residual (generation present, no credential) over and finishes.
    let retried = service.commit_merge(&identity, &plan.digest);
    assert_eq!(
        retried.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?}",
        retried.summary
    );
    let row = &store.task_results("turn:new").expect("results")[0];
    assert!(row.merge_committed_at.is_some(), "{row:?}");
    assert_eq!(merged_events(&service, "turn:new").len(), 1);
}
