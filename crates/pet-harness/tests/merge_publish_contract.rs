//! Conditional publish and rewind-credential contract for `task.merge`.
//!
//! The publish step must reject a third-party version that appears between the pre-image
//! check and the atomic replace, preserve that version, and report an unknown/conflict
//! outcome. The rewind credential is part of each file's publication: a refused credential
//! write fails that file, rolls the batch back through the shared failure path, and stops
//! further files from being written.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use pet_harness::rewind_service::RewindService;
use pet_harness::tasks::{
    ChangedPath, ChildRunContext, ChildRunOutcome, ChildRunner, ParentScope, ResultKind,
    SpawnRequest, TaskBudget, TaskConfig, TaskControlBridge, TaskService, TaskWiring,
    VerificationState, WorkspaceMode,
};
use pet_kernel::ports::{BoxFut, RewindPort, Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::{Store, StoreOptions};
use pet_tools::task_merge::TaskMerge;
use serde_json::{json, Value};

static TEST_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-merge-publish-{label}-{}-{}",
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

struct FileWriter {
    files: Vec<(String, String)>,
}

impl FileWriter {
    fn new(files: &[(&str, &str)]) -> Arc<FileWriter> {
        Arc::new(FileWriter {
            files: files
                .iter()
                .map(|(path, text)| (path.to_string(), text.to_string()))
                .collect(),
        })
    }
}

impl ChildRunner for FileWriter {
    fn run(&self, ctx: ChildRunContext, _: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            let mut changed = Vec::new();
            for (path, text) in &self.files {
                let destination = ctx.workspace_root.join(path);
                if let Some(parent) = destination.parent() {
                    let _ = std::fs::create_dir_all(parent);
                }
                std::fs::write(&destination, text.as_bytes()).expect("child write");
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

struct DeleteChild;

impl ChildRunner for DeleteChild {
    fn run(&self, ctx: ChildRunContext, _: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            std::fs::remove_file(ctx.workspace_root.join("gone.txt")).expect("child delete");
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: "deleted gone.txt".to_string(),
                changed_paths: vec![ChangedPath::deleted(
                    "gone.txt",
                    ctx.base["gone.txt"].clone(),
                )],
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

struct Rooted(Arc<dyn ChildRunner>, PathBuf);

impl ChildRunner for Rooted {
    fn run(&self, ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        self.0.run(ctx, cancel)
    }

    fn workspace_root(&self) -> Option<PathBuf> {
        Some(self.1.clone())
    }
}

fn service_with_runner(
    root: &Path,
    store: &Store,
    workspace: &Path,
    runner: Arc<dyn ChildRunner>,
) -> Arc<TaskService> {
    let runner: Arc<dyn ChildRunner> = Arc::new(Rooted(runner, workspace.to_path_buf()));
    TaskService::new(TaskConfig::new(2), runner, root.join("tasks")).with_store(store.clone())
}

fn service_with(
    root: &Path,
    store: &Store,
    workspace: &Path,
    files: &[(&str, &str)],
) -> Arc<TaskService> {
    service_with_runner(root, store, workspace, FileWriter::new(files))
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
                origin: Default::default(),
            },
        )
        .await
        .expect("spawn");
    let deadline = std::time::Instant::now() + Duration::from_secs(20);
    while service
        .list(turn)
        .iter()
        .any(|child| !child.phase.is_terminal())
    {
        assert!(
            std::time::Instant::now() < deadline,
            "the child never settled"
        );
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
}

fn merge_tool(service: &Arc<TaskService>) -> TaskMerge {
    TaskMerge(Arc::new(TaskControlBridge::new(
        Arc::clone(service),
        TaskWiring::default(),
    )))
}

fn for_identity(identity: &Identity, workspace: &Path) -> ToolContext {
    ToolContext {
        identity: identity.clone(),
        workspace_root: workspace.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

async fn prepare_with_rewind(
    service: &Arc<TaskService>,
    store: &Store,
    identity: &Identity,
    workspace: &Path,
) -> (
    String,
    TaskMerge,
    ToolContext,
    pet_kernel::ports::PreparedCall,
    Value,
) {
    let plan = service
        .prepare_merge(identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let tool = merge_tool(service);
    let ctx = for_identity(identity, workspace);
    let prepared = tool
        .prepare(&json!({"planDigest": plan.digest}), &ctx)
        .expect("merge prepare");
    let targets = tool
        .rewind_targets(&prepared, &ctx)
        .expect("rewind targets");
    let rewind = RewindService(store.clone());
    let document = rewind.prepare(identity, &targets).expect("rewind prepare");
    (plan.digest, tool, ctx, prepared, document)
}

fn publish_seam(stage: &str, path: &Path) -> String {
    format!(
        "tasks.merge.publish.{stage}.{}",
        pet_kernel::paths::display_path(path)
    )
}

fn assert_unconsumed(store: &Store, turn: &str) {
    let rows = store.task_results(turn).expect("result rows");
    assert!(!rows.is_empty(), "{rows:?}");
    assert!(
        rows.iter().all(|row| row.consumed_at.is_none()
            && row.merge_claim_at.is_none()
            && row.merge_committed_at.is_none()),
        "a rejected publish must leave no claim or credential: {rows:?}"
    );
}

/// One merge whose publish is paused at the existing `WRITE_BEFORE_PUBLISH` failpoint; a third
/// party writes a new version there. The publish must refuse to replace it and report an
/// unknown/conflicting outcome.
async fn before_publish_third_party_case(label: &str, rebuilt: bool) {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "base").unwrap();
    let store = open_store(&root);
    let service = service_with(&root, &store, &workspace, &[("a.txt", "agreed")]);
    let turn = "turn:publish-race";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn).with_operation("operation:merge-race");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    if rebuilt {
        let _ = service.end_turn(turn);
    }
    let seam = pet_kernel::failpoint::arm(pet_kernel::failpoint::WRITE_BEFORE_PUBLISH);
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let digest = plan.digest.clone();
    let task =
        tokio::task::spawn_blocking(move || commit_service.commit_merge(&commit_identity, &digest));
    let hit = seam.wait_hit(Duration::from_secs(10));
    if !hit {
        seam.release();
    }
    assert!(hit, "the merge reached the existing before-publish seam");
    std::fs::write(workspace.join("a.txt"), "third party version").expect("third party write");
    seam.release();
    let outcome = tokio::time::timeout(Duration::from_secs(10), task)
        .await
        .expect("commit finishes")
        .expect("commit joins");
    assert!(
        matches!(
            outcome.outcome,
            pet_kernel::Outcome::OutcomeUnknown | pet_kernel::Outcome::Failed
        ) && outcome.outcome != pet_kernel::Outcome::Succeeded,
        "a third-party version must not be overwritten: {:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert!(
        !outcome
            .summary
            .contains("the merge failed and was rolled back:")
            && (outcome.summary.contains("conflict")
                || outcome.summary.contains("preserved")
                || outcome.summary.contains("could NOT")),
        "the answer must state the conflict/preserved version: {}",
        outcome.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "third party version",
        "the third-party bytes must stay untouched: {:#?}",
        outcome.details
    );
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "the publish conflict is an unknown/non-clean outcome: {:?}",
        outcome.summary
    );
    assert_unconsumed(&store, turn);
    let _ = std::fs::remove_dir_all(&root);
}

/// The existing before-publish seam is the contractual injection point for both commit paths.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_existing_before_publish_seam_rejects_a_third_version() {
    let _serial = TEST_LOCK.lock().await;
    before_publish_third_party_case("in-memory", false).await;
    before_publish_third_party_case("rebuilt", true).await;
}

/// A third party creates the path the merge was about to create at the before-publish seam.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_third_party_create_at_the_publish_seam_is_preserved() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("create-race");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("seed.txt"), "seed").unwrap();
    let store = open_store(&root);
    let service = service_with(&root, &store, &workspace, &[("created.txt", "child new")]);
    let turn = "turn:create-race";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn(turn);
    let seam = pet_kernel::failpoint::arm(pet_kernel::failpoint::WRITE_BEFORE_PUBLISH);
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let digest = plan.digest.clone();
    let task =
        tokio::task::spawn_blocking(move || commit_service.commit_merge(&commit_identity, &digest));
    let hit = seam.wait_hit(Duration::from_secs(10));
    if !hit {
        seam.release();
    }
    assert!(hit, "the create reached the before-publish seam");
    std::fs::write(workspace.join("created.txt"), "third created").expect("third party create");
    seam.release();
    let outcome = tokio::time::timeout(Duration::from_secs(10), task)
        .await
        .expect("commit finishes")
        .expect("commit joins");
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("created.txt")).unwrap(),
        "third created",
        "the created third-party file must be preserved"
    );
    assert_unconsumed(&store, turn);
    let _ = std::fs::remove_dir_all(&root);
}

/// A third party writes a new version at the seam of a delete change: the delete must not remove
/// it.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_third_party_write_racing_a_delete_change_is_preserved() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("delete-change-race");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("gone.txt"), "base").unwrap();
    let store = open_store(&root);
    let service = service_with_runner(&root, &store, &workspace, Arc::new(DeleteChild));
    let turn = "turn:delete-race";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn(turn);
    let seam = pet_kernel::failpoint::arm(pet_kernel::failpoint::WRITE_BEFORE_PUBLISH);
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let digest = plan.digest.clone();
    let task =
        tokio::task::spawn_blocking(move || commit_service.commit_merge(&commit_identity, &digest));
    let hit = seam.wait_hit(Duration::from_secs(10));
    if !hit {
        seam.release();
    }
    assert!(hit, "the delete reached the before-publish seam");
    std::fs::write(workspace.join("gone.txt"), "third after delete request")
        .expect("third party write");
    seam.release();
    let outcome = tokio::time::timeout(Duration::from_secs(10), task)
        .await
        .expect("commit finishes")
        .expect("commit joins");
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("gone.txt")).unwrap(),
        "third after delete request",
        "the delete must not remove the third-party version"
    );
    assert_unconsumed(&store, turn);
    let _ = std::fs::remove_dir_all(&root);
}

/// A third party deletes the target at the seam: an update must not recreate it over the
/// deletion, and a delete of an already-absent path must not pretend it deleted something.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_third_party_delete_at_the_publish_seam_wins_over_update_and_delete() {
    let _serial = TEST_LOCK.lock().await;
    for (label, delete_change) in [("update-race", false), ("delete-race", true)] {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let target = if delete_change { "gone.txt" } else { "a.txt" };
        std::fs::write(workspace.join(target), "base").unwrap();
        let store = open_store(&root);
        let service = if delete_change {
            service_with_runner(&root, &store, &workspace, Arc::new(DeleteChild))
        } else {
            service_with(&root, &store, &workspace, &[("a.txt", "agreed")])
        };
        let turn = "turn:third-delete";
        spawn_and_settle(&service, turn, &workspace).await;
        let identity = identity_for(turn);
        let plan = service
            .prepare_merge(&identity)
            .await
            .expect("prepare runs")
            .expect("work to merge");
        let _ = service.end_turn(turn);
        let seam = pet_kernel::failpoint::arm(pet_kernel::failpoint::WRITE_BEFORE_PUBLISH);
        let commit_service = Arc::clone(&service);
        let commit_identity = identity.clone();
        let digest = plan.digest.clone();
        let task = tokio::task::spawn_blocking(move || {
            commit_service.commit_merge(&commit_identity, &digest)
        });
        let hit = seam.wait_hit(Duration::from_secs(10));
        if !hit {
            seam.release();
        }
        assert!(hit, "{label}: reached the before-publish seam");
        std::fs::remove_file(workspace.join(target)).expect("third party delete");
        seam.release();
        let outcome = tokio::time::timeout(Duration::from_secs(10), task)
            .await
            .expect("commit finishes")
            .expect("commit joins");
        assert_eq!(
            outcome.outcome,
            pet_kernel::Outcome::OutcomeUnknown,
            "{label}: {:?} {:#?}",
            outcome.summary,
            outcome.details
        );
        assert!(
            !workspace.join(target).exists(),
            "{label}: the third-party deletion must be preserved"
        );
        assert_unconsumed(&store, turn);
        let _ = std::fs::remove_dir_all(&root);
    }
}

/// Windows: once the target handle is held with the sharing constraint, an external writer
/// cannot race between the expected-digest check and the replace. Non-Windows has no mandatory
/// per-file handle sharing; the equivalent failpoint-before-check coverage above is the honest
/// cross-platform test.
#[cfg(windows)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_windows_target_handle_blocks_a_writer_inside_the_conditional_publish() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("windows-handle");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "base").unwrap();
    let store = open_store(&root);
    let service = service_with(&root, &store, &workspace, &[("a.txt", "agreed")]);
    let turn = "turn:windows-handle";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn(turn);
    let seam = pet_kernel::failpoint::arm(&publish_seam(
        "after_preimage_check",
        &workspace.join("a.txt"),
    ));
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let digest = plan.digest.clone();
    let task =
        tokio::task::spawn_blocking(move || commit_service.commit_merge(&commit_identity, &digest));
    let hit = seam.wait_hit(Duration::from_secs(5));
    if !hit {
        seam.release();
    }
    assert!(
        hit,
        "the publish reached the post-verification seam with its target handle held"
    );
    let write = std::fs::write(workspace.join("a.txt"), "mid-publish race");
    assert!(
        write.is_err(),
        "the held target handle must refuse an external writer: {write:?}"
    );
    seam.release();
    let outcome = tokio::time::timeout(Duration::from_secs(10), task)
        .await
        .expect("commit finishes")
        .expect("commit joins");
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "agreed"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// Windows: an external writer that already holds the target open is detected by the target
/// handle sharing constraint; its version is preserved rather than replaced.
#[cfg(windows)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_already_open_external_writer_is_not_overwritten() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("open-writer");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "base").unwrap();
    let store = open_store(&root);
    let service = service_with(&root, &store, &workspace, &[("a.txt", "agreed")]);
    let turn = "turn:open-writer";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn(turn);
    let held = std::fs::OpenOptions::new()
        .write(true)
        .open(workspace.join("a.txt"))
        .expect("external writer holds the target");
    let outcome = service.commit_merge(&identity, &plan.digest);
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert!(
        outcome.summary.contains("conflict") || outcome.summary.contains("preserved"),
        "{}",
        outcome.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "base",
        "the held target's bytes must not be replaced"
    );
    assert_unconsumed(&store, turn);
    drop(held);
    let _ = std::fs::remove_dir_all(&root);
}

/// Windows rename-swap race: the held handle still points to A, but a third party moved A away
/// and placed B at the target path after the pre-image check. Existence of the path is not
/// identity: the publish must compare the path's current file identity with the held handle's
/// identity, preserve B, and report a conflict/unknown outcome.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_rename_swap_after_the_preimage_check_preserves_the_swapped_file() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("rename-swap");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "base A").unwrap();
    let store = open_store(&root);
    let service = service_with(&root, &store, &workspace, &[("a.txt", "agreed")]);
    let turn = "turn:rename-swap";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn(turn);
    let seam = pet_kernel::failpoint::arm(&publish_seam(
        "after_preimage_check",
        &workspace.join("a.txt"),
    ));
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let digest = plan.digest.clone();
    let task =
        tokio::task::spawn_blocking(move || commit_service.commit_merge(&commit_identity, &digest));
    let hit = seam.wait_hit(Duration::from_secs(5));
    if !hit {
        seam.release();
    }
    assert!(
        hit,
        "the publish reached the post-verification seam while holding A"
    );
    let moved = workspace.join("a.moved");
    std::fs::rename(workspace.join("a.txt"), &moved).expect("move A away during publish");
    std::fs::write(workspace.join("a.txt"), "B replaced the path").expect("place B at the path");
    assert!(
        workspace.join("a.txt").exists(),
        "metadata still exists for B"
    );
    seam.release();
    let outcome = tokio::time::timeout(Duration::from_secs(10), task)
        .await
        .expect("commit finishes")
        .expect("commit joins");
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert!(
        outcome.summary.contains("replaced")
            || outcome.summary.contains("conflict")
            || outcome.summary.contains("preserved"),
        "{}",
        outcome.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "B replaced the path",
        "B must be preserved: {:#?}",
        outcome.details
    );
    assert_eq!(
        std::fs::read_to_string(&moved).unwrap(),
        "base A",
        "the moved A is not damaged"
    );
    assert_unconsumed(&store, turn);
    let _ = std::fs::remove_dir_all(&root);
}

/// A third-party write that lands after rollback's own state check and before the restore must
/// be preserved by the conditional restore primitive, never overwritten by a check-then-write.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_third_party_write_after_the_rollback_check_is_preserved() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("rollback-race");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "a base").unwrap();
    std::fs::write(workspace.join("b.txt"), "b base").unwrap();
    let store = open_store(&root);
    let service = service_with(
        &root,
        &store,
        &workspace,
        &[("a.txt", "a agreed"), ("b.txt", "b agreed")],
    );
    let turn = "turn:rollback-race";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn(turn);
    let second = workspace.join("b.txt");
    let mut permissions = std::fs::metadata(&second).expect("metadata").permissions();
    permissions.set_readonly(true);
    std::fs::set_permissions(&second, permissions).expect("read-only");
    let seam = pet_kernel::failpoint::arm(&format!(
        "tasks.merge.rollback.after_check_before_restore.{}",
        pet_kernel::paths::display_path(&workspace.join("a.txt"))
    ));
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let digest = plan.digest.clone();
    let task =
        tokio::task::spawn_blocking(move || commit_service.commit_merge(&commit_identity, &digest));
    let hit = seam.wait_hit(Duration::from_secs(5));
    if !hit {
        seam.release();
    }
    assert!(
        hit,
        "the rollback passed its check and paused before the conditional restore"
    );
    std::fs::write(workspace.join("a.txt"), "third during rollback")
        .expect("third party write after rollback check");
    let third_digest = pet_kernel::canonical::sha256_digest(b"third during rollback");
    seam.release();
    let outcome = tokio::time::timeout(Duration::from_secs(10), task)
        .await
        .expect("commit finishes")
        .expect("commit joins");
    #[allow(clippy::permissions_set_readonly_false)]
    {
        let mut restore = std::fs::metadata(&second).expect("metadata").permissions();
        restore.set_readonly(false);
        std::fs::set_permissions(&second, restore).expect("writable again");
    }
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert!(
        outcome.summary.contains("could NOT be fully rolled back")
            || outcome.summary.contains("conflict")
            || outcome.summary.contains("preserved"),
        "{}",
        outcome.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "third during rollback",
        "the conditional rollback must preserve the version that appeared after its check"
    );
    let details = outcome.details.clone().expect("failure details");
    assert_eq!(details["rollback"]["failedCount"], json!(1), "{details}");
    let failed = &details["rollback"]["failed"][0];
    assert_eq!(failed["path"], json!("a.txt"), "{failed}");
    assert_eq!(failed["conflict"], json!(true), "{failed}");
    assert_eq!(
        failed["observed"],
        json!(third_digest),
        "the observed digest names the preserved third version: {failed}"
    );
    assert_unconsumed(&store, turn);
    let _ = std::fs::remove_dir_all(&root);
}

/// A read-back failure after an undo must never be unwrapped as "absent" and counted as
/// restored: the created file's rollback is reported failed/unknown with the read error named.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_readback_error_during_rollback_is_not_reported_as_restored() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("rollback-readback");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("z.txt"), "z base").unwrap();
    let store = open_store(&root);
    let service = service_with(
        &root,
        &store,
        &workspace,
        &[("a_created.txt", "child created"), ("z.txt", "z agreed")],
    );
    let turn = "turn:rollback-readback";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn(turn);
    let second = workspace.join("z.txt");
    let mut permissions = std::fs::metadata(&second).expect("metadata").permissions();
    permissions.set_readonly(true);
    std::fs::set_permissions(&second, permissions).expect("read-only");
    let seam = pet_kernel::failpoint::arm(&format!(
        "tasks.merge.rollback.after_restore_before_readback.{}",
        pet_kernel::paths::display_path(&workspace.join("a_created.txt"))
    ));
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let digest = plan.digest.clone();
    let task =
        tokio::task::spawn_blocking(move || commit_service.commit_merge(&commit_identity, &digest));
    let hit = seam.wait_hit(Duration::from_secs(5));
    if !hit {
        seam.release();
    }
    assert!(
        hit,
        "the created file's rollback paused before its read-back"
    );
    // The created file was removed; replace the path with a directory so reading it back errors.
    std::fs::create_dir(workspace.join("a_created.txt")).expect("sabotage read-back path");
    seam.release();
    let outcome = tokio::time::timeout(Duration::from_secs(10), task)
        .await
        .expect("commit finishes")
        .expect("commit joins");
    #[allow(clippy::permissions_set_readonly_false)]
    {
        let mut restore = std::fs::metadata(&second).expect("metadata").permissions();
        restore.set_readonly(false);
        std::fs::set_permissions(&second, restore).expect("writable again");
    }
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    let details = outcome.details.clone().expect("failure details");
    assert_eq!(
        details["rollback"]["restoredCount"],
        json!(0),
        "a read-back error must not be counted as restored: {details}"
    );
    let failed = &details["rollback"]["failed"][0];
    assert_eq!(failed["path"], json!("a_created.txt"), "{failed}");
    assert_eq!(
        failed["observed"],
        Value::Null,
        "an unreadable path has no observed digest: {failed}"
    );
    assert!(
        failed["error"]
            .as_str()
            .is_some_and(|error| !error.is_empty()),
        "the read-back error is named: {failed}"
    );
    assert_unconsumed(&store, turn);
    let _ = std::fs::remove_dir_all(&root);
}

/// Windows: a swap that lands after the identity check and before the publish must still not
/// redirect the replace onto B. The verified file A is moved by handle to a unique backup; the
/// no-overwrite hard link then fails because B occupies the destination, so B is preserved and
/// A remains at the backup.
#[cfg(windows)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_second_swap_after_identity_check_before_publish_preserves_the_new_file() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("second-swap");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "base A").unwrap();
    let store = open_store(&root);
    let service = service_with(&root, &store, &workspace, &[("a.txt", "agreed")]);
    let turn = "turn:second-swap";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn(turn);
    let seam = pet_kernel::failpoint::arm(&publish_seam(
        "after_identity_check_before_publish",
        &workspace.join("a.txt"),
    ));
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let digest = plan.digest.clone();
    let task =
        tokio::task::spawn_blocking(move || commit_service.commit_merge(&commit_identity, &digest));
    let hit = seam.wait_hit(Duration::from_secs(5));
    if !hit {
        seam.release();
    }
    assert!(
        hit,
        "the publish reached the second seam after the identity comparison"
    );
    let moved = workspace.join("a.moved-after-identity");
    std::fs::rename(workspace.join("a.txt"), &moved).expect("move A away after identity check");
    std::fs::write(workspace.join("a.txt"), "B after identity check").expect("place B");
    seam.release();
    let outcome = tokio::time::timeout(Duration::from_secs(10), task)
        .await
        .expect("commit finishes")
        .expect("commit joins");
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert!(
        outcome.summary.contains("preserved") || outcome.summary.contains("conflict"),
        "{}",
        outcome.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "B after identity check",
        "B must be preserved, never overwritten by rename: {:#?}",
        outcome.details
    );
    let backup = std::fs::read_dir(&workspace)
        .expect("workspace lists")
        .flatten()
        .map(|entry| entry.file_name().to_string_lossy().to_string())
        .find(|name| name.contains("merge-old"))
        .expect("the verified A is kept at a unique backup");
    assert_eq!(
        std::fs::read_to_string(workspace.join(&backup)).unwrap(),
        "base A",
        "the backup holds A, not B"
    );
    assert_unconsumed(&store, turn);
    let _ = std::fs::remove_dir_all(&root);
}

/// A merge paused after staging and an ordinary write to the same target must stage in two
/// distinct files. The merge publishes its own planned bytes and records the matching after
/// digest; the ordinary write then publishes its own bytes and succeeds.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_paused_merge_and_an_ordinary_write_stage_distinct_files_and_keep_their_outcomes() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("stage-race");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "base").unwrap();
    let store = open_store(&root);
    let service = service_with(
        &root,
        &store,
        &workspace,
        &[("a.txt", "planned merge bytes")],
    );
    let turn = "turn:stage-race";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    let _ = service.end_turn(turn);
    let target = workspace.join("a.txt");
    let merge_seam = pet_kernel::failpoint::arm(&publish_seam("before_publish", &target));
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let digest = plan.digest.clone();
    let merge_task =
        tokio::task::spawn_blocking(move || commit_service.commit_merge(&commit_identity, &digest));
    let merge_hit = merge_seam.wait_hit(Duration::from_secs(5));
    if !merge_hit {
        merge_seam.release();
    }
    assert!(
        merge_hit,
        "the merge staged its bytes and paused before publish"
    );
    let ordinary_seam = pet_kernel::failpoint::arm(pet_kernel::failpoint::WRITE_BEFORE_PUBLISH);
    let ordinary_target = target.clone();
    let ordinary_task = tokio::task::spawn_blocking(move || {
        pet_tools::write_atomically(&ordinary_target, b"ordinary writer bytes")
    });
    let ordinary_hit = ordinary_seam.wait_hit(Duration::from_secs(5));
    if !ordinary_hit {
        ordinary_seam.release();
    }
    assert!(
        ordinary_hit,
        "the ordinary write staged its bytes and paused before publish"
    );
    let staging: Vec<String> = std::fs::read_dir(&workspace)
        .expect("workspace lists")
        .flatten()
        .map(|entry| entry.file_name().to_string_lossy().to_string())
        .filter(|name| name.contains(".tmp-"))
        .collect();
    // Let the merge publish first: it must publish M and record sha256(M), not the ordinary
    // writer's staged bytes. Release both seams and join both tasks before asserting so a
    // failure never leaves a blocking thread parked on a failpoint gate.
    merge_seam.release();
    let outcome = tokio::time::timeout(Duration::from_secs(10), merge_task)
        .await
        .expect("merge finishes")
        .expect("merge joins");
    let content_after_merge = std::fs::read_to_string(&target).unwrap();
    let details = outcome.details.clone().expect("merge details");
    let commits = details[pet_kernel::ports::REWIND_COMMITS_KEY]
        .as_array()
        .cloned()
        .unwrap_or_default();
    ordinary_seam.release();
    let ordinary = tokio::time::timeout(Duration::from_secs(10), ordinary_task)
        .await
        .expect("ordinary write finishes")
        .expect("ordinary write joins");
    let final_content = std::fs::read_to_string(&target).unwrap();
    let leftovers: Vec<String> = std::fs::read_dir(&workspace)
        .expect("workspace lists")
        .flatten()
        .map(|entry| entry.file_name().to_string_lossy().to_string())
        .filter(|name| name.contains(".tmp-") || name.contains("merge-old"))
        .collect();

    assert_eq!(
        staging.len(),
        2,
        "merge and ordinary write must stage in distinct files: {staging:?}"
    );
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert_eq!(
        content_after_merge, "planned merge bytes",
        "the merge must publish its own staged bytes: {:#?}",
        outcome.details
    );
    assert_eq!(commits.len(), 1, "{commits:?}");
    assert_eq!(
        commits[0]["digest"],
        json!(pet_kernel::canonical::sha256_digest(b"planned merge bytes")),
        "the recorded after digest matches the merge's published bytes: {commits:?}"
    );
    assert!(
        ordinary.is_ok(),
        "the ordinary write must succeed with its own staging file: {ordinary:?}"
    );
    assert_eq!(final_content, "ordinary writer bytes");
    assert!(
        leftovers.is_empty(),
        "no staging or backup files may remain: {leftovers:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A refused SQLite rewind-credential write fails the published file immediately: the batch is
/// rolled back through the shared failure path and no later file is written.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_rewind_credential_write_failure_rolls_back_and_reports_unknown() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("credential-refused");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "a base").unwrap();
    std::fs::write(workspace.join("b.txt"), "b base").unwrap();
    let store = open_store(&root);
    let service = service_with(
        &root,
        &store,
        &workspace,
        &[("a.txt", "a agreed"), ("b.txt", "b agreed")],
    );
    let turn = "turn:cred-refused";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn).with_operation("operation:cred-refused");
    let (_digest, tool, ctx, prepared, _document) =
        prepare_with_rewind(&service, &store, &identity, &workspace).await;
    let _ = service.end_turn(turn);
    let raw = {
        let connection = rusqlite::Connection::open(root.join("store").join("harness.sqlite3"))
            .expect("raw connection");
        connection
            .execute_batch(
                "CREATE TRIGGER refuse_rewind_credential \
                 BEFORE UPDATE ON rewind_operations \
                 WHEN NEW.document LIKE '%a.txt%' \
                 BEGIN SELECT RAISE(ABORT, 'rewind credential refused for this test'); END;",
            )
            .expect("trigger installed");
        connection
    };
    let execution = tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "a file whose credential could not be recorded is not a successful publish: {:?} {:#?}",
        execution.summary,
        execution.details
    );
    assert!(
        execution.summary.contains("rewind credential")
            && execution.summary.contains("could NOT be recorded"),
        "the failure names the credential refusal: {}",
        execution.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "a base",
        "the file whose credential failed must be rolled back"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("b.txt")).unwrap(),
        "b base",
        "no later file may be written after a credential failure"
    );
    let details = execution.details.clone().expect("failure details");
    assert_eq!(details["rewindCredentialFailed"], json!(true), "{details}");
    assert_eq!(details["rollback"]["restoredCount"], json!(1), "{details}");
    assert_unconsumed(&store, turn);
    let _ = raw.execute_batch("DROP TRIGGER refuse_rewind_credential");
    let _ = std::fs::remove_dir_all(&root);
}

/// A credential failure on the second file rolls back the first file too, stops before a later
/// file, and survives a real store reopen: the retry after the obstruction is removed commits the
/// whole batch.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_later_rewind_credential_failure_rolls_back_earlier_files_and_restarts_to_retry() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("credential-later");
    let workspace = root.join("workspace");
    for name in ["a.txt", "b.txt", "c.txt"] {
        std::fs::write(workspace.join(name), format!("{name} base")).unwrap();
    }
    let store = open_store(&root);
    let files = [
        ("a.txt", "a.txt agreed"),
        ("b.txt", "b.txt agreed"),
        ("c.txt", "c.txt agreed"),
    ];
    let service = service_with(&root, &store, &workspace, &files);
    let turn = "turn:cred-later";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn).with_operation("operation:cred-later");
    let (digest, tool, ctx, prepared, _document) =
        prepare_with_rewind(&service, &store, &identity, &workspace).await;
    let _ = service.end_turn(turn);
    // Stop at the second file's credential: the first file has already been published and its
    // credential recorded; the third file is read-only so continuing past the second would fail.
    let third = workspace.join("c.txt");
    let mut permissions = std::fs::metadata(&third).expect("metadata").permissions();
    permissions.set_readonly(true);
    std::fs::set_permissions(&third, permissions).expect("read-only");
    let raw = {
        let connection = rusqlite::Connection::open(root.join("store").join("harness.sqlite3"))
            .expect("raw connection");
        connection
            .execute_batch(
                "CREATE TRIGGER refuse_b_credential \
                 BEFORE UPDATE ON rewind_operations \
                 WHEN EXISTS ( \
                   SELECT 1 FROM json_each(NEW.document, '$.entries') \
                   WHERE json_extract(value, '$.target.normalized') LIKE '%b.txt' \
                     AND json_extract(value, '$.after') IS NOT NULL \
                 ) \
                 BEGIN SELECT RAISE(ABORT, 'rewind credential for b refused'); END;",
            )
            .expect("trigger installed");
        connection
    };
    let execution = tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    #[allow(clippy::permissions_set_readonly_false)]
    {
        let mut restore = std::fs::metadata(&third).expect("metadata").permissions();
        restore.set_readonly(false);
        std::fs::set_permissions(&third, restore).expect("writable again");
    }
    assert_eq!(
        execution.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "{:?} {:#?}",
        execution.summary,
        execution.details
    );
    assert!(
        execution.summary.contains("rewind credential")
            && execution.summary.contains("could NOT be recorded"),
        "{}",
        execution.summary
    );
    for (name, base) in [
        ("a.txt", "a.txt base"),
        ("b.txt", "b.txt base"),
        ("c.txt", "c.txt base"),
    ] {
        assert_eq!(
            std::fs::read_to_string(workspace.join(name)).unwrap(),
            base,
            "{name} must be rolled back/untouched"
        );
    }
    let details = execution.details.clone().expect("failure details");
    assert_eq!(
        details["rollback"]["restoredCount"],
        json!(2),
        "both the earlier file and the file whose credential failed are rolled back: {details}"
    );
    assert_eq!(details["rollback"]["failedCount"], json!(0), "{details}");
    assert_unconsumed(&store, turn);
    raw.execute_batch("DROP TRIGGER refuse_b_credential")
        .expect("trigger removed");
    drop(raw);
    drop(tool);
    drop(service);
    drop(store);
    // Reopen the store and retry from the rebuilt path.
    let reopened = open_store(&root);
    let restarted = service_with(&root, &reopened, &workspace, &files);
    let retried = restarted.commit_merge(&identity, &digest);
    assert_eq!(
        retried.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?} {:#?}",
        retried.summary,
        retried.details
    );
    for (name, agreed) in [
        ("a.txt", "a.txt agreed"),
        ("b.txt", "b.txt agreed"),
        ("c.txt", "c.txt agreed"),
    ] {
        assert_eq!(
            std::fs::read_to_string(workspace.join(name)).unwrap(),
            agreed
        );
    }
    let rows = reopened.task_results(turn).expect("result rows");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert!(
        rows[0].consumed_at.is_some()
            && rows[0].merge_claim_at.is_some()
            && rows[0].merge_committed_at.is_some(),
        "the retry records the claim and success credential: {rows:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// Item 1: the parent and the child both deleted the same path. Applying that deletion is
/// idempotent, and `freeze_merge` must classify the parent's absence as a deletion rather than a
/// modification with `after_sha = None`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_parent_and_child_deleting_the_same_path_commit_idempotently() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("both-delete");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("gone.txt"), "base").unwrap();
    let store = open_store(&root);
    let service = service_with_runner(&root, &store, &workspace, Arc::new(DeleteChild));
    let turn = "turn:both-delete";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn);
    std::fs::remove_file(workspace.join("gone.txt")).expect("parent also deletes");
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("prepare runs")
        .expect("work to merge");
    assert!(
        plan.conflicts.is_empty(),
        "parent delete + child delete is idempotent, not a conflict: {:?}",
        plan.conflicts
    );
    let outcome = service.commit_merge(&identity, &plan.digest);
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert!(!workspace.join("gone.txt").exists());
    let _ = std::fs::remove_dir_all(&root);
}

/// Item 1: a parent delete against a child modification and a parent modification against a
/// child delete are both `DeleteVsModify`; neither side's version is silently applied.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn parent_child_delete_modify_directions_are_delete_vs_modify_conflicts() {
    let _serial = TEST_LOCK.lock().await;
    {
        let root = temp_root("parent-delete-child-modify");
        let workspace = root.join("workspace");
        std::fs::write(workspace.join("a.txt"), "base").unwrap();
        let store = open_store(&root);
        let service = service_with(&root, &store, &workspace, &[("a.txt", "child edit")]);
        let turn = "turn:parent-delete-child-modify";
        spawn_and_settle(&service, turn, &workspace).await;
        let identity = identity_for(turn);
        std::fs::remove_file(workspace.join("a.txt")).expect("parent deletes");
        let plan = service
            .prepare_merge(&identity)
            .await
            .expect("prepare runs")
            .expect("work to merge");
        assert!(
            plan.conflicts
                .iter()
                .any(|conflict| conflict["kind"] == json!("delete_vs_modify")),
            "parent delete + child modify must be DeleteVsModify: {:?}",
            plan.conflicts
        );
        let outcome = service.commit_merge(&identity, &plan.digest);
        assert_ne!(
            outcome.outcome,
            pet_kernel::Outcome::Succeeded,
            "{:?}",
            outcome.summary
        );
        assert!(
            !workspace.join("a.txt").exists(),
            "the parent's deletion is kept"
        );
        let _ = std::fs::remove_dir_all(&root);
    }
    {
        let root = temp_root("parent-modify-child-delete");
        let workspace = root.join("workspace");
        std::fs::write(workspace.join("gone.txt"), "base").unwrap();
        let store = open_store(&root);
        let service = service_with_runner(&root, &store, &workspace, Arc::new(DeleteChild));
        let turn = "turn:parent-modify-child-delete";
        spawn_and_settle(&service, turn, &workspace).await;
        let identity = identity_for(turn);
        std::fs::write(workspace.join("gone.txt"), "parent third version").unwrap();
        let plan = service
            .prepare_merge(&identity)
            .await
            .expect("prepare runs")
            .expect("work to merge");
        assert!(
            plan.conflicts
                .iter()
                .any(|conflict| conflict["kind"] == json!("delete_vs_modify")),
            "parent modify + child delete must be DeleteVsModify: {:?}",
            plan.conflicts
        );
        let outcome = service.commit_merge(&identity, &plan.digest);
        assert_ne!(
            outcome.outcome,
            pet_kernel::Outcome::Succeeded,
            "{:?}",
            outcome.summary
        );
        assert_eq!(
            std::fs::read_to_string(workspace.join("gone.txt")).unwrap(),
            "parent third version",
            "the parent's version is kept for review"
        );
        let _ = std::fs::remove_dir_all(&root);
    }
}

fn rewind_entry<'a>(documents: &'a [Value], path: &str) -> &'a Value {
    documents
        .iter()
        .flat_map(|document| document["entries"].as_array().into_iter().flatten())
        .find(|entry| entry["target"]["normalized"] == json!(path))
        .unwrap_or_else(|| panic!("no rewind entry for {path}: {documents:?}"))
}

/// Item 2: a multi-file merge publishes `a.txt`, fails on `b.txt`, and completes rollback. The
/// disk is back at base, so the per-file `after` credential persisted during publish must be
/// withdrawn/restored to prepared before `settle` runs; an exit before settle must not leave a
/// committed credential for bytes the merge did not keep.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_rolled_back_merge_withdraws_the_persisted_per_file_rewind_credential_before_settle() {
    let _serial = TEST_LOCK.lock().await;
    for rebuilt in [false, true] {
        let label = if rebuilt {
            "rollback-rewind-rebuilt"
        } else {
            "rollback-rewind-frozen"
        };
        let root = temp_root(label);
        let workspace = root.join("workspace");
        std::fs::write(workspace.join("a.txt"), "a base").unwrap();
        std::fs::write(workspace.join("b.txt"), "b base").unwrap();
        let store = open_store(&root);
        let service = service_with(
            &root,
            &store,
            &workspace,
            &[("a.txt", "a agreed"), ("b.txt", "b agreed")],
        );
        let turn = format!("turn:{label}");
        spawn_and_settle(&service, &turn, &workspace).await;
        let identity = identity_for(&turn).with_operation("operation:merge-rollback-rewind");
        let (_digest, tool, ctx, prepared, document) =
            prepare_with_rewind(&service, &store, &identity, &workspace).await;
        let a_path = pet_kernel::paths::display_path(&workspace.join("a.txt"));
        let b_path = pet_kernel::paths::display_path(&workspace.join("b.txt"));
        if rebuilt {
            let _ = service.end_turn(&turn);
        }
        let second = workspace.join("b.txt");
        let mut permissions = std::fs::metadata(&second).expect("metadata").permissions();
        permissions.set_readonly(true);
        std::fs::set_permissions(&second, permissions).expect("read-only");
        let execution = tool
            .execute(&prepared, ctx.clone(), CancelToken::new())
            .await;
        #[allow(clippy::permissions_set_readonly_false)]
        {
            let mut restore = std::fs::metadata(&second).expect("metadata").permissions();
            restore.set_readonly(false);
            std::fs::set_permissions(&second, restore).expect("writable again");
        }
        assert_ne!(
            execution.outcome,
            pet_kernel::Outcome::Succeeded,
            "{label}: the second file failed: {:?} {:#?}",
            execution.summary,
            execution.details
        );
        assert_eq!(
            std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
            "a base",
            "{label}: the published file must be rolled back"
        );
        assert_eq!(
            std::fs::read_to_string(workspace.join("b.txt")).unwrap(),
            "b base"
        );
        // No `RewindService::settle` ran: this is the exit-before-settle evidence.
        let documents = store
            .rewind_read(&identity, &turn)
            .expect("raw rewind documents");
        let a_entry = rewind_entry(&documents, &a_path);
        assert!(
            a_entry.get("after").is_none(),
            "{label}: a rolled-back path must not keep a persisted `after`: {a_entry}"
        );
        let root_document = documents
            .iter()
            .find(|document| {
                document["identity"]["operationId"] == json!("operation:merge-rollback-rewind")
            })
            .expect("operation document");
        assert_eq!(
            root_document["status"],
            json!("prepared"),
            "{label}: rollback restores the prepared state: {root_document}"
        );
        let rewind = RewindService(store.clone());
        let entries = rewind.entries(&identity, &turn).expect("entries");
        let folded_a = entries
            .iter()
            .find(|entry| entry["target"]["normalized"] == json!(a_path))
            .expect("folded a entry");
        assert_ne!(
            folded_a["status"],
            json!("committed"),
            "{label}: disk is base, so the ledger must not claim committed merge bytes: {folded_a}"
        );
        assert!(folded_a.get("after").is_none(), "{folded_a}");
        assert!(
            entries.iter().all(|entry| {
                entry["target"]["normalized"] != json!(b_path) || entry["status"] != "committed"
            }),
            "{label}: the failed second file has no committed credential either: {entries:?}"
        );
        rewind
            .settle(&identity, document, &execution)
            .expect("settle after rollback");
        let documents = store
            .rewind_read(&identity, &turn)
            .expect("raw rewind documents");
        let a_entry = rewind_entry(&documents, &a_path);
        assert!(a_entry.get("after").is_none(), "{label}: {a_entry}");
        let settled = rewind
            .entries(&identity, &turn)
            .expect("entries after settle");
        assert!(
            settled
                .iter()
                .all(|entry| entry["status"] != "committed" && entry.get("after").is_none()),
            "{label}: after settle no committed fake credential remains: {settled:?}"
        );
        drop(prepared);
        let _ = std::fs::remove_dir_all(&root);
    }
}

/// Item 2: a third-party version written while rollback is about to restore the first file is
/// preserved, never overwritten or reported as restored.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_third_version_during_rollback_is_not_overwritten_or_reported_restored() {
    let _serial = TEST_LOCK.lock().await;
    let root = temp_root("rollback-third-rewind");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "a base").unwrap();
    std::fs::write(workspace.join("b.txt"), "b base").unwrap();
    let store = open_store(&root);
    let service = service_with(
        &root,
        &store,
        &workspace,
        &[("a.txt", "a agreed"), ("b.txt", "b agreed")],
    );
    let turn = "turn:rollback-third-rewind";
    spawn_and_settle(&service, turn, &workspace).await;
    let identity = identity_for(turn).with_operation("operation:merge-third-rewind");
    let (digest, _tool, _ctx, _prepared, _document) =
        prepare_with_rewind(&service, &store, &identity, &workspace).await;
    let _ = service.end_turn(turn);
    let second = workspace.join("b.txt");
    let mut permissions = std::fs::metadata(&second).expect("metadata").permissions();
    permissions.set_readonly(true);
    std::fs::set_permissions(&second, permissions).expect("read-only");
    let a_display = pet_kernel::paths::display_path(&workspace.join("a.txt"));
    let seam =
        pet_kernel::failpoint::arm(&format!("tasks.merge.rollback.before_restore.{a_display}"));
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let commit_digest = digest.clone();
    let task = tokio::task::spawn_blocking(move || {
        commit_service.commit_merge(&commit_identity, &commit_digest)
    });
    let hit = seam.wait_hit(Duration::from_secs(10));
    if !hit {
        seam.release();
    }
    assert!(hit, "rollback reached its before-restore seam");
    std::fs::write(workspace.join("a.txt"), "third during rollback").unwrap();
    let third_digest = pet_kernel::canonical::sha256_digest(b"third during rollback");
    seam.release();
    let outcome = tokio::time::timeout(Duration::from_secs(10), task)
        .await
        .expect("commit finishes")
        .expect("commit joins");
    #[allow(clippy::permissions_set_readonly_false)]
    {
        let mut restore = std::fs::metadata(&second).expect("metadata").permissions();
        restore.set_readonly(false);
        std::fs::set_permissions(&second, restore).expect("writable again");
    }
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "third during rollback",
        "the third version must win and stay untouched"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("b.txt")).unwrap(),
        "b base"
    );
    let details = outcome.details.clone().expect("failure details");
    assert_eq!(details["rollback"]["restoredCount"], json!(0), "{details}");
    assert_eq!(details["rollback"]["failedCount"], json!(1), "{details}");
    assert_eq!(details["rollback"]["conflictCount"], json!(1), "{details}");
    assert_eq!(
        details["rollback"]["failed"][0]["observed"],
        json!(third_digest),
        "{details}"
    );
    assert!(
        !outcome
            .summary
            .contains("the merge failed and was rolled back"),
        "the answer must not claim a clean restore: {}",
        outcome.summary
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[cfg(windows)]
fn windows_short_path(path: &Path) -> Option<PathBuf> {
    use std::os::windows::ffi::{OsStrExt, OsStringExt};
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetShortPathNameW(long: *const u16, short: *mut u16, len: u32) -> u32;
    }
    let wide: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
    let mut buffer = vec![0u16; 4096];
    let length =
        unsafe { GetShortPathNameW(wide.as_ptr(), buffer.as_mut_ptr(), buffer.len() as u32) };
    if length == 0 || length as usize >= buffer.len() {
        return None;
    }
    buffer.truncate(length as usize);
    Some(PathBuf::from(std::ffi::OsString::from_wide(&buffer)))
}

async fn assert_delete_merge_under_workspace_root(
    workspace_arg: &Path,
    actual_workspace: &Path,
    root: &Path,
    turn: &str,
    label: &str,
) {
    std::fs::write(actual_workspace.join("gone.txt"), "base").expect("seed gone.txt");
    let store = open_store(root);
    let service = service_with_runner(root, &store, workspace_arg, Arc::new(DeleteChild));
    spawn_and_settle(&service, turn, workspace_arg).await;
    let identity = identity_for(turn).with_operation("operation:delete-noncanonical-root");
    let (_digest, tool, ctx, prepared, _document) =
        prepare_with_rewind(&service, &store, &identity, workspace_arg).await;
    let physical = format!(
        "{}/gone.txt",
        pet_kernel::paths::display_path(actual_workspace)
    );
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::Outcome::Succeeded,
        "{label}: a delete merge must record its physical credential: {:?} {:#?}",
        execution.summary,
        execution.details
    );
    assert!(
        !actual_workspace.join("gone.txt").exists(),
        "{label}: the deletion was applied"
    );
    let documents = store
        .rewind_read(&identity, turn)
        .expect("raw rewind documents");
    let entry = rewind_entry(&documents, &physical);
    assert_eq!(
        entry["after"]["state"],
        json!("absent"),
        "{label}: credential_path and prepare target.normalized share the physical path: {entry}"
    );
    let entries = RewindService(store.clone())
        .entries(&identity, turn)
        .expect("entries");
    let folded = entries
        .iter()
        .find(|entry| entry["target"]["normalized"] == json!(physical))
        .unwrap_or_else(|| panic!("{label}: no folded entry for {physical}: {entries:?}"));
    assert_eq!(folded["status"], json!("committed"), "{label}: {folded}");
    let _ = std::fs::remove_dir_all(root);
}

/// Item 3: with a junction, relative or 8.3 workspace root, a delete merge's persisted
/// `credential_path` and the `prepare` target's `normalized` path must be the same physical
/// identity.
#[cfg(windows)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_delete_merge_matches_prepare_and_credential_paths_for_noncanonical_roots() {
    let _serial = TEST_LOCK.lock().await;
    {
        let root = temp_root("root-junction");
        let actual = root.join("workspace");
        let link = root.join("junction-root");
        let output = std::process::Command::new("cmd")
            .args(["/c", "mklink", "/J"])
            .arg(&link)
            .arg(&actual)
            .output()
            .expect("run mklink");
        assert!(
            output.status.success(),
            "the junction counterexample must be runnable: {}",
            String::from_utf8_lossy(&output.stdout)
        );
        assert_delete_merge_under_workspace_root(
            &link,
            &actual,
            &root,
            "turn:delete-junction-root",
            "junction",
        )
        .await;
        let _ = std::fs::remove_dir(&link);
        let _ = std::fs::remove_dir_all(&root);
    }
    {
        let root = temp_root("root-relative");
        let actual = root.join("workspace");
        let previous = std::env::current_dir().expect("cwd");
        struct CwdGuard(std::path::PathBuf);
        impl Drop for CwdGuard {
            fn drop(&mut self) {
                let _ = std::env::set_current_dir(&self.0);
            }
        }
        let _guard = CwdGuard(previous);
        std::env::set_current_dir(&root).expect("enter scratch root");
        assert_delete_merge_under_workspace_root(
            Path::new("workspace"),
            &actual,
            &root,
            "turn:delete-relative-root",
            "relative",
        )
        .await;
    }
    {
        let root = temp_root("root-short");
        let actual = root.join("workspace-long-short-name-12345");
        std::fs::create_dir_all(&actual).expect("long workspace");
        let short = windows_short_path(&actual).unwrap_or_else(|| {
            panic!(
                "the 8.3 counterexample must resolve on this volume: {}",
                actual.display()
            )
        });
        assert!(
            short.exists(),
            "the 8.3 counterexample must resolve on this volume: {}",
            short.display()
        );
        assert_delete_merge_under_workspace_root(
            &short,
            &actual,
            &root,
            "turn:delete-short-root",
            "8.3-short",
        )
        .await;
    }
}

/// Item 5: `task.merge` has one commit barrier after the before-scan. A cancel observed before
/// that barrier must not publish; a cancel that lands after the barrier must return the committed
/// fact instead of disguising it as "cancelled before writing".
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_cancel_before_the_merge_commit_barrier_never_publishes_and_after_returns_the_committed_fact(
) {
    let _serial = TEST_LOCK.lock().await;
    for after_barrier in [false, true] {
        let label = if after_barrier {
            "cancel-after-barrier"
        } else {
            "cancel-before-barrier"
        };
        let root = temp_root(label);
        let workspace = root.join("workspace");
        std::fs::write(workspace.join("a.txt"), "base").unwrap();
        let store = open_store(&root);
        let service = service_with(&root, &store, &workspace, &[("a.txt", "agreed")]);
        let turn = format!("turn:{label}");
        spawn_and_settle(&service, &turn, &workspace).await;
        let identity = identity_for(&turn).with_operation("operation:merge-barrier");
        let plan = service
            .prepare_merge(&identity)
            .await
            .expect("prepare runs")
            .expect("work to merge");
        let tool = Arc::new(merge_tool(&service));
        let ctx = for_identity(&identity, &workspace);
        let prepared = tool
            .prepare(&json!({"planDigest": plan.digest}), &ctx)
            .expect("merge prepare");
        let stage = if after_barrier {
            "after_barrier"
        } else {
            "before_barrier"
        };
        let root_text = pet_kernel::paths::display_path(&workspace);
        let seam = pet_kernel::failpoint::arm(&format!("task.merge.commit.{stage}.{root_text}"));
        let cancel = CancelToken::new();
        let task_tool = Arc::clone(&tool);
        let task_prepared = prepared.clone();
        let task_ctx = ctx.clone();
        let task_cancel = cancel.clone();
        let task = tokio::spawn(async move {
            task_tool
                .execute(&task_prepared, task_ctx, task_cancel)
                .await
        });
        let hit = seam.wait_hit(Duration::from_secs(5));
        if !hit {
            seam.release();
        }
        assert!(
            hit,
            "{label}: the merge reached the {stage} seam after its before-scan"
        );
        cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        seam.release();
        let execution = tokio::time::timeout(Duration::from_secs(10), task)
            .await
            .expect("execute finishes")
            .expect("execute joins");
        if after_barrier {
            assert_eq!(
                execution.outcome,
                pet_kernel::Outcome::Succeeded,
                "{label}: after the barrier the committed fact is returned: {:?} {:#?}",
                execution.summary,
                execution.details
            );
            assert!(
                execution.side_effect_started,
                "{label}: the committed write really happened"
            );
            assert_eq!(
                std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
                "agreed",
                "{label}: cancellation after the barrier must not undo or hide the commit"
            );
            let details = execution.details.clone().expect("details");
            assert_eq!(
                details["written"],
                json!(["a.txt"]),
                "{label}: the committed path is reported: {details}"
            );
        } else {
            assert_eq!(
                execution.outcome,
                pet_kernel::Outcome::NotStarted,
                "{label}: cancel before the barrier returns not started: {:?} {:#?}",
                execution.summary,
                execution.details
            );
            assert!(!execution.side_effect_started, "{label}");
            assert_eq!(
                execution.error_class,
                Some(pet_kernel::ErrorClass::Cancelled),
                "{label}"
            );
            assert_eq!(
                std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
                "base",
                "{label}: nothing may be published before the barrier"
            );
            assert_unconsumed(&store, &turn);
        }
        let _ = std::fs::remove_dir_all(&root);
    }
}

const MERGE_CRASH_CHILD: &str = "PET_MERGE_CRASH_CHILD";
const MERGE_CRASH_ROOT: &str = "PET_MERGE_CRASH_ROOT";
const MERGE_CRASH_WORKSPACE: &str = "PET_MERGE_CRASH_WORKSPACE";
const MERGE_CRASH_TURN: &str = "PET_MERGE_CRASH_TURN";
const MERGE_CRASH_DIGEST: &str = "PET_MERGE_CRASH_DIGEST";
const MERGE_CRASH_SEAM: &str = "PET_MERGE_CRASH_SEAM";
const MERGE_CRASH_MARKER: &str = "PET_MERGE_CRASH_MARKER";

#[cfg(windows)]
fn publish_after_rename_seam(destination: &Path) -> String {
    format!(
        "tasks.merge.publish.after_rename_before_link.{}",
        pet_kernel::paths::strip_verbatim(&destination.display().to_string())
    )
}

#[cfg(windows)]
fn publish_after_link_seam(destination: &Path) -> String {
    format!(
        "tasks.merge.publish.after_link_before_cleanup.{}",
        pet_kernel::paths::display_path(destination)
    )
}

#[cfg(windows)]
fn windows_backups_for_target(workspace: &Path, target_name: &str) -> Vec<PathBuf> {
    let prefix = format!(".{target_name}.");
    let mut backups: Vec<PathBuf> = std::fs::read_dir(workspace)
        .expect("workspace lists")
        .flatten()
        .map(|entry| entry.path())
        .filter(|path| {
            let Some(name) = path.file_name().and_then(|name| name.to_str()) else {
                return false;
            };
            let Some(rest) = name.strip_prefix(&prefix) else {
                return false;
            };
            let Some(rest) = rest.strip_suffix(".merge-old") else {
                return false;
            };
            let Some((pid, sequence)) = rest.split_once('-') else {
                return false;
            };
            !pid.is_empty()
                && !sequence.is_empty()
                && pid.bytes().all(|byte| byte.is_ascii_digit())
                && sequence.bytes().all(|byte| byte.is_ascii_digit())
        })
        .collect();
    backups.sort();
    backups
}

/// Subprocess driver for the Windows crash-before-hard-link proof. It is inert unless spawned by
/// the parent test with the env flag set.
#[cfg(windows)]
#[test]
fn windows_merge_recovery_child_driver() {
    if std::env::var(MERGE_CRASH_CHILD).is_err() {
        return;
    }
    let root = PathBuf::from(std::env::var(MERGE_CRASH_ROOT).expect("root"));
    let workspace = PathBuf::from(std::env::var(MERGE_CRASH_WORKSPACE).expect("workspace"));
    let turn = std::env::var(MERGE_CRASH_TURN).expect("turn");
    let digest = std::env::var(MERGE_CRASH_DIGEST).expect("digest");
    let seam_name = std::env::var(MERGE_CRASH_SEAM).expect("seam");
    let marker = PathBuf::from(std::env::var(MERGE_CRASH_MARKER).expect("marker"));
    let store = open_store(&root);
    let service = service_with(&root, &store, &workspace, &[("a.txt", "agreed")]);
    let identity = identity_for(&turn);
    let seam = pet_kernel::failpoint::arm(&seam_name);
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let commit_digest = digest.clone();
    let _commit = std::thread::spawn(move || {
        let _ = commit_service.commit_merge(&commit_identity, &commit_digest);
    });
    if !seam.wait_hit(Duration::from_secs(10)) {
        let _ = std::fs::write(&marker, "miss");
        std::process::exit(4);
    }
    let _ = std::fs::write(&marker, "hit");
    loop {
        std::thread::park();
    }
}

#[cfg(windows)]
async fn wait_for_store_lease(root: &Path) {
    loop {
        match Store::open(StoreOptions::new(
            root.join("store"),
            "profile:f3b",
            "instance:f3b",
            1,
        )) {
            Ok(store) => {
                drop(store);
                return;
            }
            Err(pet_store::StoreError::LeaseHeld { .. }) => {
                tokio::task::yield_now().await;
            }
            Err(error) => panic!("the setup store could not be reopened: {error}"),
        }
    }
}

#[cfg(windows)]
async fn setup_windows_merge_crash(label: &str) -> (PathBuf, PathBuf, String, String) {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "base").unwrap();
    std::fs::write(workspace.join("ordinary.txt"), "keep me").unwrap();
    std::fs::write(workspace.join("notes.merge-old"), "ordinary decoy").unwrap();
    std::fs::write(workspace.join(".a.txt.merge-old"), "not our name").unwrap();
    let digest = {
        let store = open_store(&root);
        let service = service_with(&root, &store, &workspace, &[("a.txt", "agreed")]);
        let turn = format!("turn:{label}");
        spawn_and_settle(&service, &turn, &workspace).await;
        let identity = identity_for(&turn);
        let plan = service
            .prepare_merge(&identity)
            .await
            .expect("prepare runs")
            .expect("work to merge");
        plan.digest
    };
    // The spawned settlement task may still hold an `Arc<TaskService>` (and therefore the
    // store's single-writer lease) for a moment. Wait until the lease is free so the crash
    // child, a different process, can open the same store on its first try.
    wait_for_store_lease(&root).await;
    (root, workspace, format!("turn:{label}"), digest)
}

/// Spawn the real test binary as a child, let it reach the Windows seam after moving `a.txt`
/// aside and before the hard link publishes the new bytes, then kill it abruptly.
#[cfg(windows)]
fn kill_windows_merge_child_at_seam(
    root: &Path,
    workspace: &Path,
    turn: &str,
    digest: &str,
    seam_name: &str,
) {
    use std::process::{Command, Stdio};
    let marker = root.join("crash-marker");
    let _ = std::fs::remove_file(&marker);
    let mut child = Command::new(std::env::current_exe().expect("test binary"))
        .args([
            "--exact",
            "windows_merge_recovery_child_driver",
            "--test-threads=1",
        ])
        .env(MERGE_CRASH_CHILD, "1")
        .env(MERGE_CRASH_ROOT, root)
        .env(MERGE_CRASH_WORKSPACE, workspace)
        .env(MERGE_CRASH_TURN, turn)
        .env(MERGE_CRASH_DIGEST, digest)
        .env(MERGE_CRASH_SEAM, seam_name)
        .env(MERGE_CRASH_MARKER, &marker)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("spawn the crash child");
    let deadline = std::time::Instant::now() + Duration::from_secs(15);
    let reached = loop {
        if let Ok(text) = std::fs::read_to_string(&marker) {
            if text == "hit" {
                break true;
            }
            if text == "miss" {
                break false;
            }
        }
        if let Some(status) = child.try_wait().expect("poll the crash child") {
            panic!("the crash child left before the seam marker ({status:?})");
        }
        if std::time::Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            panic!("the crash child never reported the requested seam {seam_name}");
        }
        std::thread::yield_now();
    };
    assert!(reached, "the child reached the requested seam {seam_name}");
    child.kill().expect("kill the stopped child");
    let status = child.wait().expect("reap the child");
    assert!(
        !status.success(),
        "the probe ends in an abrupt kill, not a clean exit: {status:?}"
    );
}

#[cfg(windows)]
fn kill_windows_merge_child_before_hard_link(
    root: &Path,
    workspace: &Path,
    turn: &str,
    digest: &str,
) {
    let seam = publish_after_rename_seam(&workspace.join("a.txt"));
    kill_windows_merge_child_at_seam(root, workspace, turn, digest, &seam);
}

#[cfg(windows)]
fn assert_killed_before_link_state(workspace: &Path) {
    assert!(
        !workspace.join("a.txt").exists(),
        "the rename moved A aside before the hard link ran"
    );
    let backups = windows_backups_for_target(workspace, "a.txt");
    assert_eq!(
        backups.len(),
        1,
        "exactly one unique merge-old backup holds A: {backups:?}"
    );
    assert_eq!(
        std::fs::read_to_string(&backups[0]).unwrap(),
        "base",
        "the backup is the verified pre-image A"
    );
    for (name, content) in [
        ("ordinary.txt", "keep me"),
        ("notes.merge-old", "ordinary decoy"),
        (".a.txt.merge-old", "not our name"),
    ] {
        assert_eq!(
            std::fs::read_to_string(workspace.join(name)).unwrap(),
            content,
            "an ordinary file must never be cleared: {name}"
        );
    }
}

/// Item 4: kill Windows between `rename A -> merge-old` and `hard_link staged -> A`. Startup
/// recovery recognizes the unique merge-old, restores A, leaves ordinary files alone, and the
/// next merge commits to the definite new state.
#[cfg(windows)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_windows_kill_between_rename_and_hard_link_recovers_on_startup_and_next_merge() {
    let _serial = TEST_LOCK.lock().await;
    let (root, workspace, turn, digest) = setup_windows_merge_crash("kill-before-link").await;
    kill_windows_merge_child_before_hard_link(&root, &workspace, &turn, &digest);
    assert_killed_before_link_state(&workspace);

    let store = open_store(&root);
    let restarted = service_with(&root, &store, &workspace, &[("a.txt", "agreed")]);
    let report = restarted.reconcile_after_restart();
    assert!(
        report.failure.is_none(),
        "startup recovery must succeed: {report:?}"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "base",
        "startup restores the verified pre-image from the unique merge-old"
    );
    assert!(
        windows_backups_for_target(&workspace, "a.txt").is_empty(),
        "the restored backup has been consumed/removed"
    );
    for (name, content) in [
        ("ordinary.txt", "keep me"),
        ("notes.merge-old", "ordinary decoy"),
        (".a.txt.merge-old", "not our name"),
    ] {
        assert_eq!(
            std::fs::read_to_string(workspace.join(name)).unwrap(),
            content,
            "startup recovery must not clear ordinary files: {name}"
        );
    }
    let identity = identity_for(&turn);
    let outcome = restarted.commit_merge(&identity, &digest);
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "agreed"
    );
    assert!(windows_backups_for_target(&workspace, "a.txt").is_empty());
    let _ = std::fs::remove_dir_all(&root);
}

/// Item 4: the next merge itself performs the recovery; a third-party B at the missing target is
/// never overwritten and the recovery clue is preserved until B is gone.
#[cfg(windows)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_windows_kill_before_link_is_recovered_by_next_merge_and_never_overwrites_third_party() {
    let _serial = TEST_LOCK.lock().await;
    let (root, workspace, turn, digest) = setup_windows_merge_crash("kill-before-link-next").await;
    kill_windows_merge_child_before_hard_link(&root, &workspace, &turn, &digest);
    assert_killed_before_link_state(&workspace);

    let backup = windows_backups_for_target(&workspace, "a.txt").remove(0);
    std::fs::write(workspace.join("a.txt"), "third party B").unwrap();
    let store = open_store(&root);
    let service = service_with(&root, &store, &workspace, &[("a.txt", "agreed")]);
    let identity = identity_for(&turn);
    let failed = service.commit_merge(&identity, &digest);
    assert_ne!(
        failed.outcome,
        pet_kernel::Outcome::Succeeded,
        "an existing third-party target must not be overwritten by recovery: {:?} {:#?}",
        failed.summary,
        failed.details
    );
    assert!(
        failed.summary.contains("merge-old")
            || failed.summary.contains("backup")
            || failed.summary.contains("merge backup"),
        "the refusal names the preserved recovery clue: {}",
        failed.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "third party B",
        "recovery must never overwrite third-party B"
    );
    assert_eq!(
        std::fs::read_to_string(&backup).unwrap(),
        "base",
        "the merge-old recovery clue is preserved, not silently dropped"
    );
    assert_unconsumed(&store, &turn);
    let _ = std::fs::remove_file(workspace.join("a.txt"));
    let outcome = service.commit_merge(&identity, &digest);
    assert_eq!(
        outcome.outcome,
        pet_kernel::Outcome::Succeeded,
        "the next merge recovers once the target is free: {:?} {:#?}",
        outcome.summary,
        outcome.details
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "agreed"
    );
    assert!(windows_backups_for_target(&workspace, "a.txt").is_empty());
    let _ = std::fs::remove_dir_all(&root);
}

/// Item 4: a kill after the hard link published the new bytes but before mark-delete/removal of
/// the merge-old backup leaves the completed clue on disk. Startup recovery recognizes the unique
/// backup (and its staging link) and completes cleanup to a definite state without touching
/// ordinary files.
#[cfg(windows)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_windows_kill_after_link_before_cleanup_completes_the_recovery_clue() {
    let _serial = TEST_LOCK.lock().await;
    let (root, workspace, turn, digest) = setup_windows_merge_crash("kill-after-link").await;
    let seam = publish_after_link_seam(&workspace.join("a.txt"));
    kill_windows_merge_child_at_seam(&root, &workspace, &turn, &digest, &seam);
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "agreed",
        "the hard link published the new bytes before the kill"
    );
    let backups = windows_backups_for_target(&workspace, "a.txt");
    assert_eq!(
        backups.len(),
        1,
        "the unfinished cleanup left its merge-old clue: {backups:?}"
    );
    assert_eq!(
        std::fs::read_to_string(&backups[0]).unwrap(),
        "base",
        "the clue still holds the verified pre-image"
    );
    let store = open_store(&root);
    let restarted = service_with(&root, &store, &workspace, &[("a.txt", "agreed")]);
    let report = restarted.reconcile_after_restart();
    assert!(
        report.failure.is_none(),
        "startup completes the leftover cleanup: {report:?}"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).unwrap(),
        "agreed",
        "the published bytes stay at the target"
    );
    assert!(
        windows_backups_for_target(&workspace, "a.txt").is_empty(),
        "the completed cleanup consumes the merge-old clue"
    );
    let leftovers: Vec<String> = std::fs::read_dir(&workspace)
        .expect("workspace lists")
        .flatten()
        .map(|entry| entry.file_name().to_string_lossy().to_string())
        .filter(|name| name.contains(".tmp-"))
        .collect();
    assert!(
        leftovers.is_empty(),
        "the completed staging link is cleaned too: {leftovers:?}"
    );
    for (name, content) in [
        ("ordinary.txt", "keep me"),
        ("notes.merge-old", "ordinary decoy"),
        (".a.txt.merge-old", "not our name"),
    ] {
        assert_eq!(
            std::fs::read_to_string(workspace.join(name)).unwrap(),
            content,
            "ordinary files survive recovery: {name}"
        );
    }
    assert!(
        restarted.reconcile_after_restart().failure.is_none(),
        "recovery is idempotent once the clue is consumed"
    );
    let _ = std::fs::remove_dir_all(&root);
}
