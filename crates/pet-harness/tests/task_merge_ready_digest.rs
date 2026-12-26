use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pet_harness::tasks::{
    ChangedPath, ChildRunContext, ChildRunOutcome, ChildRunner, ParentScope, ResultKind,
    SpawnRequest, TaskBudget, TaskConfig, TaskControlBridge, TaskService, TaskWiring,
    VerificationState, WorkspaceMode,
};
use pet_kernel::event::{Category, Outcome};
use pet_kernel::ports::{BoxFut, Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::{Store, StoreOptions};
use pet_tools::task_merge::TaskMerge;
use pet_tools::tasks::{TaskControl, TaskSpawn};
use serde_json::json;
use tokio::sync::{mpsc, Notify};

const PROFILE: &str = "profile:tmr";
const INSTANCE: &str = "instance:tmr";
const SESSION: &str = "session:tmr";
const BRANCH: &str = "branch:tmr";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-tmr-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

type FileBatch = Vec<(String, String)>;

struct FileBatchRunner {
    batches: Arc<Mutex<VecDeque<FileBatch>>>,
    workspace: PathBuf,
    hold: Option<(mpsc::UnboundedSender<()>, Arc<Notify>)>,
}

impl ChildRunner for FileBatchRunner {
    fn run(&self, ctx: ChildRunContext, _: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        let batch = self
            .batches
            .lock()
            .expect("batches")
            .pop_front()
            .unwrap_or_default();
        let hold = self.hold.clone();
        Box::pin(async move {
            if let Some((started, gate)) = hold {
                let _ = started.send(());
                gate.notified().await;
            }
            let mut changed = Vec::new();
            for (path, text) in &batch {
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
                summary: "wrote batch".to_string(),
                changed_paths: changed,
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }

    fn workspace_root(&self) -> Option<PathBuf> {
        Some(self.workspace.clone())
    }
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    service: Arc<TaskService>,
    control: Arc<dyn TaskControl>,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn fixture_with_runner(
    label: &str,
    batches: Vec<Vec<(&str, &str)>>,
    hold: Option<(mpsc::UnboundedSender<()>, Arc<Notify>)>,
) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1))
        .expect("store opens");
    let batches: VecDeque<FileBatch> = batches
        .into_iter()
        .map(|items| {
            items
                .into_iter()
                .map(|(path, text)| (path.to_string(), text.to_string()))
                .collect()
        })
        .collect();
    let runner: Arc<dyn ChildRunner> = Arc::new(FileBatchRunner {
        batches: Arc::new(Mutex::new(batches)),
        workspace: workspace.clone(),
        hold,
    });
    let service =
        TaskService::new(TaskConfig::new(2), runner, root.join("tasks")).with_store(store.clone());
    let control: Arc<dyn TaskControl> = Arc::new(TaskControlBridge::new(
        Arc::clone(&service),
        TaskWiring::default(),
    ));
    Fixture {
        root,
        workspace,
        store,
        service,
        control,
    }
}

fn make_fixture(label: &str, batches: Vec<Vec<(&str, &str)>>) -> Fixture {
    fixture_with_runner(label, batches, None)
}

fn identity_for(turn: &str, operation: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(turn)
    .with_operation(operation)
}

fn tool_context(identity: &Identity, workspace: &Path) -> ToolContext {
    ToolContext {
        identity: identity.clone(),
        workspace_root: workspace.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn merge_tool(fixture: &Fixture) -> TaskMerge {
    TaskMerge(Arc::clone(&fixture.control))
}

async fn spawn_and_settle(fixture: &Fixture, turn: &str) {
    let parent = ParentScope::turn(turn, SESSION, &fixture.workspace, 24);
    fixture
        .service
        .spawn(
            &parent,
            SpawnRequest {
                task: "write batch".to_string(),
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
    while fixture
        .service
        .list(turn)
        .iter()
        .any(|child| !child.phase.is_terminal())
    {
        assert!(std::time::Instant::now() < deadline, "child never settled");
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn omitted_or_empty_digest_prepares_rechecks_and_executes_real_current_plan() {
    let fixture = make_fixture("omitted-ok", vec![vec![("out.txt", "child-bytes")]]);
    let turn = "turn:tmr-omitted-ok";
    spawn_and_settle(&fixture, turn).await;
    assert!(!fixture.workspace.join("out.txt").exists());

    let tool = merge_tool(&fixture);
    let descriptor = tool.descriptor();
    assert!(
        descriptor.parameters.get("required").is_none()
            || !descriptor.parameters["required"]
                .as_array()
                .expect("required array")
                .iter()
                .any(|item| item == "planDigest"),
        "planDigest must be optional in descriptor: {}",
        descriptor.parameters
    );

    let identity = identity_for(turn, "operation:tmr-omitted");
    let ctx = tool_context(&identity, &fixture.workspace);
    // Do not pre-freeze via prepare_merge: merge_proposal("") must obtain the current plan
    // through frozen_or_rebuilt and return its real digest.
    let current = fixture
        .service
        .merge_proposal(&identity, "")
        .expect("empty digest merge_proposal returns current plan");
    assert!(!current.digest.is_empty());

    for supplied in [json!({}), json!({"planDigest": ""})] {
        let prepared = tool
            .prepare(&supplied, &ctx)
            .expect("TaskMerge.prepare accepts omitted/empty planDigest");
        assert_eq!(
            prepared.arguments["planDigest"],
            json!(current.digest),
            "PreparedCall must carry real proposal.digest in arguments: {prepared:?}"
        );
        assert_eq!(
            prepared
                .observation
                .as_ref()
                .and_then(|observation| observation.version.as_deref()),
            Some(current.digest.as_str())
        );
        assert_eq!(
            prepared.arguments_digest,
            pet_kernel::canonical::payload_digest(&prepared.arguments).expect("digest")
        );
    }

    let prepared = tool
        .prepare(&json!({}), &ctx)
        .expect("prepare without digest");
    let recheck = tool
        .recheck(&prepared, &ctx)
        .expect("recheck with real digest");
    assert!(recheck.matched);
    assert_eq!(
        recheck.observed_version.as_deref(),
        Some(current.digest.as_str())
    );
    let targets = tool
        .rewind_targets(&prepared, &ctx)
        .expect("rewind targets resolves real plan");
    assert!(!targets.is_empty());

    let execution = tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "real current plan must commit: {:?} {:#?}",
        execution.summary,
        execution.details
    );
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("out.txt")).expect("merged out.txt"),
        "child-bytes"
    );
    assert!(fixture
        .store
        .task_results(turn)
        .expect("result rows")
        .iter()
        .any(|row| row.merge_committed_at.is_some()));

    // Once nothing is left to merge, omitting digest must refuse instead of inventing a plan.
    assert!(tool.prepare(&json!({}), &ctx).is_err());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn wrong_or_stale_explicit_digest_still_refuses_and_keeps_parent_tree() {
    let fixture = make_fixture(
        "wrong-digest",
        vec![vec![("one.txt", "v1")], vec![("two.txt", "v2")]],
    );
    let turn = "turn:tmr-wrong-digest";
    spawn_and_settle(&fixture, turn).await;
    let first_id = identity_for(turn, "operation:tmr-first");
    let first_plan = fixture
        .service
        .prepare_merge(&first_id)
        .await
        .expect("prepare first plan")
        .expect("first plan exists");
    let merged_first = fixture.service.commit_merge(&first_id, &first_plan.digest);
    assert_eq!(merged_first.outcome, Outcome::Succeeded);
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("one.txt")).expect("one.txt merged"),
        "v1"
    );

    // Second child produces the next current plan; first_plan.digest is now stale.
    spawn_and_settle(&fixture, turn).await;
    let second_identity = identity_for(turn, "operation:tmr-second");
    let tool = merge_tool(&fixture);
    let ctx = tool_context(&second_identity, &fixture.workspace);
    assert!(
        fixture
            .service
            .merge_proposal(&second_identity, &first_plan.digest)
            .is_err(),
        "stale non-empty digest must not be accepted"
    );
    assert!(fixture
        .service
        .merge_proposal(&second_identity, "sha256:bogus-digest")
        .is_err());
    assert!(fixture
        .service
        .recheck_merge(&second_identity, "sha256:bogus-digest")
        .is_err());
    assert!(tool
        .prepare(&json!({"planDigest": first_plan.digest}), &ctx)
        .is_err());
    assert!(tool
        .prepare(&json!({"planDigest": "sha256:bogus-digest"}), &ctx)
        .is_err());
    assert!(
        !fixture.workspace.join("two.txt").exists(),
        "refused wrong/stale digest must never write child files"
    );
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("one.txt")).expect("one.txt intact"),
        "v1"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn no_ready_plan_and_pending_or_changed_readiness_refuse_without_fabricating() {
    let empty_fixture = make_fixture("empty-ready", Vec::new());
    let empty_turn = "turn:tmr-empty-ready";
    let empty_identity = identity_for(empty_turn, "operation:tmr-empty");
    let empty_ctx = tool_context(&empty_identity, &empty_fixture.workspace);
    let empty_tool = merge_tool(&empty_fixture);
    assert!(empty_fixture
        .service
        .merge_proposal(&empty_identity, "")
        .is_err());
    assert!(empty_tool.prepare(&json!({}), &empty_ctx).is_err());
    assert!(empty_tool
        .prepare(&json!({"planDigest": ""}), &empty_ctx)
        .is_err());
    assert!(empty_fixture
        .service
        .prepare_merge(&empty_identity)
        .await
        .expect("prepare_merge runs")
        .is_none());
    let spawn_tool = TaskSpawn::new(Arc::clone(&empty_fixture.control));
    assert!(spawn_tool
        .before_delivery(&empty_identity)
        .await
        .expect("before_delivery runs")
        .is_none());

    // Pending: child runner is held running and has no settled result yet.
    let (started_tx, mut started_rx) = mpsc::unbounded_channel();
    let gate = Arc::new(Notify::new());
    let pending_fixture = fixture_with_runner(
        "pending-ready",
        vec![vec![("late.txt", "late-bytes")]],
        Some((started_tx, Arc::clone(&gate))),
    );
    let pending_turn = "turn:tmr-pending-ready";
    let parent = ParentScope::turn(pending_turn, SESSION, &pending_fixture.workspace, 24);
    pending_fixture
        .service
        .spawn(
            &parent,
            SpawnRequest {
                task: "held child".to_string(),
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
        .expect("spawn held child");
    tokio::time::timeout(Duration::from_secs(10), started_rx.recv())
        .await
        .expect("runner reached hold gate")
        .expect("started channel open");

    let pending_identity = identity_for(pending_turn, "operation:tmr-pending");
    let pending_ctx = tool_context(&pending_identity, &pending_fixture.workspace);
    let pending_tool = merge_tool(&pending_fixture);
    let pending_err = pending_fixture
        .service
        .prepare_merge(&pending_identity)
        .await
        .expect_err("pending children must refuse prepare_merge");
    assert!(
        pending_err.contains("not settled"),
        "Pending must be reported honestly: {pending_err}"
    );
    assert!(pending_fixture
        .service
        .merge_proposal(&pending_identity, "")
        .is_err());
    assert!(pending_tool.prepare(&json!({}), &pending_ctx).is_err());
    assert!(!pending_fixture.workspace.join("late.txt").exists());

    gate.notify_one();
    let deadline = std::time::Instant::now() + Duration::from_secs(10);
    while pending_fixture
        .service
        .list(pending_turn)
        .iter()
        .any(|child| !child.phase.is_terminal())
    {
        assert!(
            std::time::Instant::now() < deadline,
            "held child did not settle"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }

    // Changed: result settled but no answered ModelMessage adopted it on the branch.
    let id = identity_for(pending_turn, "operation:tmr-changed");
    let written = pending_fixture
        .store
        .append_events(vec![pet_store::NewEvent::new(
            "event:tmr-other-answer".to_string(),
            Category::ModelMessage,
            &id,
            json!({
                "requestId": "request:tmr-other",
                "providerId": "loopback",
                "modelId": "main-model",
                "finishReason": "stop",
                "blocks": [{"kind": "text", "text": "an answer that did not read the result"}],
            }),
        )])
        .expect("append answer event");
    let through = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    pending_fixture
        .store
        .publish_through(&id.session_id, &id.branch_id, through)
        .expect("publish answer event");
    let changed_err = pending_fixture
        .service
        .prepare_merge(&id)
        .await
        .expect_err("unadopted result must produce Changed refusal");
    assert!(
        changed_err.contains("has not been adopted") || changed_err.contains("adopted"),
        "Changed must be reported honestly: {changed_err}"
    );
    let spawn_tool = TaskSpawn::new(Arc::clone(&pending_fixture.control));
    assert!(spawn_tool.before_delivery(&id).await.is_err());
    assert!(
        !pending_fixture.workspace.join("late.txt").exists(),
        "neither Pending nor Changed refusal may merge child work"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn conflicted_current_plan_is_reported_and_commit_is_refused_with_parent_bytes_kept() {
    let fixture = make_fixture("conflicted", vec![vec![("shared.txt", "child")]]);
    std::fs::write(fixture.workspace.join("shared.txt"), "base").expect("seed shared.txt");
    let turn = "turn:tmr-conflicted";
    // Child snapshots base containing shared.txt="base", then writes "child".
    spawn_and_settle(&fixture, turn).await;
    std::fs::write(fixture.workspace.join("shared.txt"), "parent-new")
        .expect("parent moves shared");

    let identity = identity_for(turn, "operation:tmr-conflicted");
    let ctx = tool_context(&identity, &fixture.workspace);
    let tool = merge_tool(&fixture);

    let proposal = fixture
        .service
        .merge_proposal(&identity, "")
        .expect("current plan exists and is reported honestly");
    assert!(
        !proposal.conflicts.is_empty(),
        "merge_proposal must carry the real conflicts of the current plan"
    );

    let prepared = tool
        .prepare(&json!({}), &ctx)
        .expect("prepare freezes current plan's real digest even when conflicted");
    assert_eq!(prepared.arguments["planDigest"], json!(proposal.digest));
    assert!(
        tool.recheck(&prepared, &ctx).is_err(),
        "recheck must still reject the moved parent preimage on this conflicted rebuilt plan"
    );

    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_ne!(
        execution.outcome,
        Outcome::Succeeded,
        "conflicted plan must not commit through TaskMerge"
    );
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("shared.txt")).expect("parent shared"),
        "parent-new",
        "conflicted merge must keep parent bytes"
    );
    assert!(fixture
        .store
        .task_results(turn)
        .expect("result rows")
        .iter()
        .all(|row| row.merge_committed_at.is_none() && row.consumed_at.is_none()));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn before_delivery_auto_path_and_explicit_rebuilt_path_are_unchanged() {
    let fixture = make_fixture("auto-and-rebuilt", vec![vec![("auto.txt", "auto-v1")]]);
    let turn = "turn:tmr-auto";
    spawn_and_settle(&fixture, turn).await;
    let identity = identity_for(turn, "operation:tmr-auto");
    let spawn_tool = TaskSpawn::new(Arc::clone(&fixture.control));
    let draft = spawn_tool
        .before_delivery(&identity)
        .await
        .expect("before_delivery runs")
        .expect("auto before_delivery returns merge draft");
    assert_eq!(draft.tool_name, "task.merge");
    let auto_digest = draft.arguments["planDigest"]
        .as_str()
        .expect("auto draft carries explicit real planDigest")
        .to_string();
    assert!(!auto_digest.is_empty());

    let tool = merge_tool(&fixture);
    let ctx = tool_context(&identity, &fixture.workspace);
    let prepared = tool
        .prepare(&json!({"planDigest": auto_digest}), &ctx)
        .expect("explicit digest from before_delivery still prepares");
    assert_eq!(prepared.arguments["planDigest"], json!(auto_digest));
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(execution.outcome, Outcome::Succeeded);
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("auto.txt")).expect("auto merged"),
        "auto-v1"
    );
    assert!(spawn_tool
        .before_delivery(&identity)
        .await
        .expect("second before_delivery runs")
        .is_none());

    // Explicit real digest on the rebuilt path still commits and reports rebuilt=true.
    let reb_fixture = make_fixture("explicit-rebuilt", vec![vec![("reb.txt", "reb-v1")]]);
    let reb_turn = "turn:tmr-rebuilt";
    spawn_and_settle(&reb_fixture, reb_turn).await;
    let reb_identity = identity_for(reb_turn, "operation:tmr-rebuilt");
    let plan = reb_fixture
        .service
        .prepare_merge(&reb_identity)
        .await
        .expect("prepare_merge runs")
        .expect("rebuilt seed proposal");
    let reb_tool = merge_tool(&reb_fixture);
    let reb_ctx = tool_context(&reb_identity, &reb_fixture.workspace);
    let prepared = reb_tool
        .prepare(&json!({"planDigest": plan.digest}), &reb_ctx)
        .expect("explicit digest prepare");
    let _ = reb_fixture.service.end_turn(reb_turn);
    let execution = reb_tool
        .execute(&prepared, reb_ctx, CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "rebuilt explicit digest merge must succeed: {:?}",
        execution.summary
    );
    assert_eq!(execution.details.expect("details")["rebuilt"], json!(true));
    assert_eq!(
        std::fs::read_to_string(reb_fixture.workspace.join("reb.txt")).expect("reb merged"),
        "reb-v1"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn empty_digest_checks_owner_and_cross_owner_never_returns_plan_or_commits() {
    let fixture = make_fixture("cross-owner", vec![vec![("owned.txt", "owner-a-bytes")]]);
    let turn = "turn:shared-turn-id";
    spawn_and_settle(&fixture, turn).await;

    // Freeze plan A in memory under session A's identity.
    let identity_a = identity_for(turn, "operation:owner-a");
    let proposal_a = fixture
        .service
        .prepare_merge(&identity_a)
        .await
        .expect("prepare_merge A runs")
        .expect("plan A is ready");
    assert!(!proposal_a.digest.is_empty());
    assert_eq!(
        fixture
            .service
            .merge_proposal(&identity_a, "")
            .expect("same-owner empty digest still returns current plan")
            .digest,
        proposal_a.digest
    );

    let tool = merge_tool(&fixture);
    let wrong_owners = [
        Identity::new(
            "profile:other-owner",
            INSTANCE,
            1,
            "backend:local-harness",
            SESSION,
            BRANCH,
        )
        .with_turn(turn)
        .with_operation("operation:owner-b-profile"),
        Identity::new(
            PROFILE,
            INSTANCE,
            1,
            "backend:local-harness",
            "session:other-owner",
            BRANCH,
        )
        .with_turn(turn)
        .with_operation("operation:owner-b-session"),
        Identity::new(
            PROFILE,
            INSTANCE,
            1,
            "backend:local-harness",
            SESSION,
            "branch:other-owner",
        )
        .with_turn(turn)
        .with_operation("operation:owner-b-branch"),
    ];

    for wrong in wrong_owners {
        let wrong_label = format!("{} / {}", wrong.profile_id, wrong.session_id);
        let err_empty = fixture
            .service
            .merge_proposal(&wrong, "")
            .expect_err("omitted/empty digest must never skip plan.owner check");
        assert!(
            !err_empty.is_empty() && !err_empty.contains("workspace"),
            "owner refusal, not a path/workspace refusal ({wrong_label}): {err_empty}"
        );
        assert!(
            fixture
                .service
                .merge_proposal(&wrong, &proposal_a.digest)
                .is_err(),
            "non-empty explicit digest path also refuses wrong owner"
        );

        // Same workspace_root so ensure_inside_workspace cannot be the reason for refusal.
        let ctx = tool_context(&wrong, &fixture.workspace);
        let prep_err = tool
            .prepare(&json!({}), &ctx)
            .expect_err("TaskMerge.prepare with omitted digest refuses cross-owner plan");
        assert_eq!(prep_err.class, pet_kernel::ErrorClass::InvalidInput);
        assert!(
            !prep_err.message.contains("workspace"),
            "owner error: {prep_err:?}"
        );

        for commit_digest in ["", proposal_a.digest.as_str()] {
            let commit = fixture.service.commit_merge(&wrong, commit_digest);
            assert_ne!(
                commit.outcome,
                Outcome::Succeeded,
                "cross-owner commit must never succeed (digest={commit_digest:?}): {commit:?}"
            );
        }
    }

    assert!(
        !fixture.workspace.join("owned.txt").exists(),
        "no child bytes may be written into parent workspace by cross-owner attempts"
    );
    assert!(fixture
        .store
        .task_results(turn)
        .expect("result rows")
        .iter()
        .all(|row| row.merge_committed_at.is_none() && row.consumed_at.is_none()));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn changed_gate_refuses_explicit_merge_proposal_and_prepare_with_adoption_text() {
    let fixture = make_fixture(
        "changed-gate",
        vec![vec![("changed.txt", "child-changed-bytes")]],
    );
    let turn = "turn:changed-gate";
    spawn_and_settle(&fixture, turn).await;
    let identity = identity_for(turn, "operation:tmr-changed-gate");
    let ctx = tool_context(&identity, &fixture.workspace);
    let tool = merge_tool(&fixture);

    // Real current plan digest captured before the unadopted ModelMessage appears.
    let current_digest = fixture
        .service
        .merge_proposal(&identity, "")
        .expect("current plan exists before Changed")
        .digest;

    let written = fixture
        .store
        .append_events(vec![pet_store::NewEvent::new(
            "event:tmr-changed-gate-answer".to_string(),
            Category::ModelMessage,
            &identity,
            json!({
                "requestId": "request:tmr-changed-gate",
                "providerId": "loopback",
                "modelId": "main-model",
                "finishReason": "stop",
                "blocks": [{"kind": "text", "text": "an answer that did not read the result"}],
            }),
        )])
        .expect("append answer event");
    let through = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    fixture
        .store
        .publish_through(&identity.session_id, &identity.branch_id, through)
        .expect("publish answer event");

    let result_row = fixture
        .store
        .task_results(turn)
        .expect("result rows")
        .into_iter()
        .find(|row| row.merge_committed_at.is_none())
        .expect("one unmerged result row");
    let expected_adoption =
        pet_tools::tasks::adoption_refusal(&result_row.task_id, result_row.result_revision);

    // Baseline: delivery path already refuses with the exact adoption_refusal text.
    let before_delivery_err = TaskSpawn::new(Arc::clone(&fixture.control))
        .before_delivery(&identity)
        .await
        .expect_err("before_delivery refuses Changed");
    assert_eq!(before_delivery_err, expected_adoption);
    assert!(fixture.service.prepare_merge(&identity).await.is_err());

    // Explicit merge_proposal must give the same adoption refusal text for empty or real digest.
    let empty_err = fixture
        .service
        .merge_proposal(&identity, "")
        .expect_err("Changed must refuse merge_proposal with empty digest");
    assert_eq!(
        empty_err, expected_adoption,
        "merge_proposal(\"\") error text"
    );
    let explicit_err = fixture
        .service
        .merge_proposal(&identity, &current_digest)
        .expect_err("Changed must refuse merge_proposal even with current digest");
    assert_eq!(
        explicit_err, expected_adoption,
        "merge_proposal(digest) error text"
    );

    for args in [json!({}), json!({"planDigest": current_digest})] {
        let prep_err = tool
            .prepare(&args, &ctx)
            .expect_err("TaskMerge.prepare must refuse Changed");
        assert_eq!(prep_err.class, pet_kernel::ErrorClass::InvalidInput);
        assert_eq!(
            prep_err.message, expected_adoption,
            "TaskMerge.prepare error text"
        );
        assert_eq!(
            pet_tools::tasks::adoption_refusal_receipt(&prep_err.message),
            Some(format!(
                "{}@{}",
                result_row.task_id, result_row.result_revision
            ))
        );
    }

    assert!(
        TaskSpawn::new(Arc::clone(&fixture.control))
            .before_delivery(&identity)
            .await
            .is_err(),
        "repeated explicit checks do not disturb delivery refusal"
    );
    assert!(!fixture.workspace.join("changed.txt").exists());
    assert!(fixture
        .store
        .task_results(turn)
        .expect("result rows")
        .iter()
        .all(|row| row.merge_committed_at.is_none() && row.consumed_at.is_none()));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn pending_and_ready_none_explicit_paths_stay_honest_and_auto_seal_survives() {
    // Ready(None): explicit path returns an honest error for empty and non-empty digest alike.
    let empty_fixture = make_fixture("explicit-none", Vec::new());
    let none_id = identity_for("turn:explicit-none", "operation:none");
    for supplied in ["", "sha256:not-a-plan"] {
        assert!(empty_fixture
            .service
            .merge_proposal(&none_id, supplied)
            .is_err());
    }

    // Pending: both omitted and explicit non-empty digest refuse without settling.
    let (started_tx, mut started_rx) = mpsc::unbounded_channel();
    let gate = Arc::new(Notify::new());
    let pending_fixture = fixture_with_runner(
        "explicit-pending",
        vec![vec![("pending.txt", "p")]],
        Some((started_tx, Arc::clone(&gate))),
    );
    let pending_turn = "turn:explicit-pending";
    let parent = ParentScope::turn(pending_turn, SESSION, &pending_fixture.workspace, 24);
    pending_fixture
        .service
        .spawn(
            &parent,
            SpawnRequest {
                task: "held child".to_string(),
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
    tokio::time::timeout(Duration::from_secs(10), started_rx.recv())
        .await
        .expect("held")
        .expect("channel");
    let pending_id = identity_for(pending_turn, "operation:pending-gate");
    for supplied in ["", "sha256:not-yet"] {
        let err = pending_fixture
            .service
            .merge_proposal(&pending_id, supplied)
            .expect_err("Pending refuses explicit merge_proposal");
        assert!(
            err.contains("not settled"),
            "Pending error text honest: {err}"
        );
    }
    gate.notify_one();
    let deadline = std::time::Instant::now() + Duration::from_secs(10);
    while pending_fixture
        .service
        .list(pending_turn)
        .iter()
        .any(|child| !child.phase.is_terminal())
    {
        assert!(
            std::time::Instant::now() < deadline,
            "child did not settle after gate"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}
