//! `isolated_write` resume 的工作区连续性：续跑必须继承上一代隔离目录的盘上结果，
//! 同时 `base`/`base_digest` 仍是父工作区快照、代目录隔离与首次 spawn 语义不变。

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use serde_json::json;
use tokio::sync::{mpsc, oneshot};

use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::tasks::{
    ChildIdentity, ChildPlan, ChildRunContext, ChildRunOutcome, ChildRunner, ChildSpawnFacts,
    ParentScope, ResultKind, SpawnRequest, TaskBudget, TaskConfig, TaskError, TaskResult,
    TaskService, VerificationState, WorkspaceMode,
};
use pet_kernel::event::Outcome;
use pet_kernel::ports::BoxFut;
use pet_kernel::CancelToken;
use pet_store::{Store, StoreOptions};

const TURN: &str = "turn:swarm-resume";
const SESSION: &str = "session:swarm-resume";
const PROFILE: &str = "profile:swarm-resume";
const INSTANCE: &str = "instance:swarm-resume";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-swarm-resume-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store opens")
}

fn seed_connections(store: &Store) {
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:main"),
        "test-key-for-resume",
    );
    let document = json!({
        "connections": [{
            "connectionId": "conn:main",
            "label": "main",
            "protocol": "openai_chat",
            "baseUrl": "http://127.0.0.1:9/v1",
            "credentialRef": "provider/main",
            "models": [{"id": "main-model", "facts": {
                "contextWindow": {"value": 131072, "source": "user"},
                "maxOutputTokens": {"value": 8192, "source": "user"},
                "toolCalling": {"state": "supported", "source": "user"}
            }}]
        }],
        "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model"},
        "fishSchool": {"enabled": true},
    });
    let service = ConfigService::new(store.clone());
    let current = service
        .get(ConfigService::CONNECTIONS)
        .expect("read connections")
        .map(|row| row.revision);
    match service
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: current,
                patch: document,
                mutation_id: format!("mutation:resume-{}", pet_kernel::time::now_epoch_millis()),
            },
            &LiveState::idle(),
        )
        .expect("patch runs")
    {
        PatchReply::Committed(_) => {}
        PatchReply::Conflict(_) => panic!("the seed patch conflicted"),
    }
}

struct GateInfo {
    instruction: String,
    workspace_root: PathBuf,
    run_generation: u64,
    out_txt_at_start: Option<String>,
    partial_txt_at_start: Option<String>,
    out_txt_in_base: bool,
    base_digest: String,
}

#[derive(Debug)]
struct GateReply {
    writes: Vec<(&'static str, &'static str)>,
    deletes: Vec<&'static str>,
    kind: ResultKind,
    summary: &'static str,
}

struct GateRequest {
    info: GateInfo,
    reply: oneshot::Sender<GateReply>,
}

struct GatedRunner {
    workspace: PathBuf,
    tx: mpsc::UnboundedSender<GateRequest>,
}

impl GatedRunner {
    async fn drive(
        tx: mpsc::UnboundedSender<GateRequest>,
        ctx: ChildRunContext,
        cancel: CancelToken,
    ) -> ChildRunOutcome {
        let read = |name: &str| std::fs::read_to_string(ctx.workspace_root.join(name)).ok();
        let info = GateInfo {
            instruction: ctx.instruction.clone(),
            workspace_root: ctx.workspace_root.clone(),
            run_generation: ctx.run_generation,
            out_txt_at_start: read("out.txt"),
            partial_txt_at_start: read("partial.txt"),
            out_txt_in_base: ctx.base.contains_key("out.txt"),
            base_digest: ctx.base_digest.clone(),
        };
        let (reply_tx, reply_rx) = oneshot::channel();
        if tx
            .send(GateRequest {
                info,
                reply: reply_tx,
            })
            .is_err()
        {
            return cancelled_outcome(&ctx);
        }
        let reply = tokio::select! {
            biased;
            _ = cancel.cancelled() => None,
            value = reply_rx => value.ok(),
        };
        match reply {
            None => cancelled_outcome(&ctx),
            Some(reply) => {
                for (relative, content) in &reply.writes {
                    let target = ctx.workspace_root.join(relative);
                    if let Some(parent) = target.parent() {
                        std::fs::create_dir_all(parent).expect("write parent");
                    }
                    std::fs::write(&target, content.as_bytes()).expect("child write");
                }
                for relative in &reply.deletes {
                    let target = ctx.workspace_root.join(relative);
                    if target.exists() {
                        std::fs::remove_file(&target).expect("child delete");
                    }
                }
                let changed_paths = if ctx.workspace_mode.may_write() {
                    TaskService::changes_of(&ctx, &ctx.workspace_root)
                } else {
                    Vec::new()
                };
                ChildRunOutcome {
                    kind: reply.kind,
                    summary: reply.summary.to_string(),
                    changed_paths,
                    artifact_refs: Vec::new(),
                    verification_state: VerificationState::Unverified,
                }
            }
        }
    }
}

fn cancelled_outcome(ctx: &ChildRunContext) -> ChildRunOutcome {
    ChildRunOutcome {
        kind: ResultKind::Cancelled,
        summary: "cancelled at gate".to_string(),
        changed_paths: TaskService::changes_of(ctx, &ctx.workspace_root),
        artifact_refs: Vec::new(),
        verification_state: VerificationState::Unverified,
    }
}

struct GatePlan {
    tx: mpsc::UnboundedSender<GateRequest>,
}

impl ChildPlan for GatePlan {
    fn identity(&self) -> Option<ChildIdentity> {
        Some(ChildIdentity {
            provider: "openai-compatible:conn:main".to_string(),
            model_id: "main-model".to_string(),
            connection_id: Some("conn:main".to_string()),
            protocol: Some("openai_chat".to_string()),
        })
    }

    fn into_run(
        self: Box<Self>,
        ctx: ChildRunContext,
        cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        Box::pin(GatedRunner::drive(self.tx, ctx, cancel))
    }
}

impl ChildRunner for GatedRunner {
    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        Ok(Some(Box::new(GatePlan {
            tx: self.tx.clone(),
        })))
    }

    fn run(&self, ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(GatedRunner::drive(self.tx.clone(), ctx, cancel))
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
    rx: mpsc::UnboundedReceiver<GateRequest>,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn fixture(label: &str) -> Fixture {
    fixture_with_cap(label, 4)
}

fn fixture_with_cap(label: &str, cap: usize) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = open_store(&root);
    seed_connections(&store);
    let (tx, rx) = mpsc::unbounded_channel();
    let runner = Arc::new(GatedRunner {
        workspace: workspace.clone(),
        tx,
    });
    let service = TaskService::new(TaskConfig::new(cap), runner, root.join("tasks"))
        .with_store(store.clone());
    Fixture {
        root,
        workspace,
        store,
        service,
        rx,
    }
}

fn identity() -> pet_kernel::Identity {
    pet_kernel::Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        "branch:main",
    )
    .with_turn(TURN)
}

async fn next_gate(fixture: &mut Fixture) -> GateRequest {
    tokio::time::timeout(Duration::from_secs(30), fixture.rx.recv())
        .await
        .expect("a child run reaches the gate before timeout")
        .expect("gate channel still open")
}

fn spawn_request(task: &str) -> SpawnRequest {
    SpawnRequest {
        task: task.to_string(),
        workspace_mode: WorkspaceMode::IsolatedWrite,
        allowed_paths: Vec::new(),
        budget: TaskBudget::requests(4),
        deadline_ms: None,
        role_id: None,
        detach: false,
        origin: Default::default(),
    }
}

async fn merge_current(fixture: &Fixture) {
    let proposal = fixture
        .service
        .prepare_merge(&identity())
        .await
        .expect("merge readiness")
        .expect("there is an unmerged result");
    assert!(
        proposal.conflicts.is_empty(),
        "conflicts: {:?}",
        proposal.conflicts
    );
    let execution = fixture.service.commit_merge(&identity(), &proposal.digest);
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "merge failed: {:?} {:?}",
        execution.summary,
        execution.details
    );
}

fn reply(writes: Vec<(&'static str, &'static str)>, kind: ResultKind) -> GateReply {
    GateReply {
        writes,
        deletes: Vec::new(),
        kind,
        summary: "scripted child outcome",
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn resumed_isolated_child_sees_gen1_unmerged_files_and_merges_cumulative_result() {
    let mut f = fixture("committed-unmerged");
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 write out.txt"))
        .await
        .expect("spawn gen1");

    let gen1 = next_gate(&mut f).await;
    assert_eq!(gen1.info.instruction, "gen1 write out.txt");
    assert_eq!(gen1.info.out_txt_at_start, None);
    assert!(!gen1.info.out_txt_in_base);
    let gen1_dir = gen1.info.workspace_root.clone();
    let gen1_base_digest = gen1.info.base_digest.clone();
    gen1.reply
        .send(reply(
            vec![("out.txt", "v1-content")],
            ResultKind::Committed,
        ))
        .expect("release gen1");
    let gen1_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");
    assert_eq!(gen1_result.kind, ResultKind::Committed);
    assert!(gen1_result
        .changed_paths
        .iter()
        .any(|c| c.path == "out.txt"));
    assert!(
        !f.workspace.join("out.txt").exists(),
        "precondition: gen1 result has not been merged into the parent tree"
    );

    let resume = f
        .service
        .resume_child(TURN, SESSION, &receipt.task_id, "gen2 add extra.txt only")
        .await
        .expect("resume accepted");
    assert_eq!(resume.status, "running", "{resume:?}");

    let gen2 = next_gate(&mut f).await;
    assert_eq!(gen2.info.run_generation, 2);
    assert_ne!(
        gen2.info.workspace_root, gen1_dir,
        "each generation must keep its own directory"
    );
    assert!(
        !gen2.info.out_txt_in_base,
        "ctx.base must still be the parent snapshot (no out.txt), not the child's gen1 tree"
    );
    assert_eq!(
        gen2.info.base_digest, gen1_base_digest,
        "ctx.base_digest still describes the parent snapshot"
    );
    assert_eq!(
        gen2.info.out_txt_at_start.as_deref(),
        Some("v1-content"),
        "resumed child workspace {} must start with gen1's unmerged out.txt",
        gen2.info.workspace_root.display()
    );

    gen2.reply
        .send(reply(
            vec![("extra.txt", "extra-content")],
            ResultKind::Committed,
        ))
        .expect("release gen2");
    let gen2_result: TaskResult = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen2 settled");
    assert_eq!(gen2_result.result_revision, 2);
    assert_eq!(gen2_result.kind, ResultKind::Committed);
    let paths: Vec<&str> = gen2_result
        .changed_paths
        .iter()
        .map(|change| change.path.as_str())
        .collect();
    assert!(
        paths.contains(&"out.txt") && paths.contains(&"extra.txt"),
        "gen2 changed_paths must include both gen1 and gen2 changes, got {paths:?}"
    );

    merge_current(&f).await;
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("out.txt")).expect("merged out.txt"),
        "v1-content"
    );
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("extra.txt")).expect("merged extra.txt"),
        "extra-content"
    );
    assert_eq!(
        std::fs::read_to_string(gen1_dir.join("out.txt")).expect("gen1 source untouched"),
        "v1-content",
        "previous generation directory must not be removed or overwritten by the resume"
    );
    assert_eq!(
        f.store
            .task_generation(&receipt.task_id)
            .expect("generation"),
        Some(2)
    );
    let merged_rows = f.store.task_results(TURN).expect("durable results");
    let gen2_row = merged_rows
        .iter()
        .find(|row| row.task_id == receipt.task_id && row.result_revision == 2)
        .expect("gen2 result row");
    assert!(
        gen2_row.merge_committed_at.is_some(),
        "gen2 merge_committed_at recorded: {gen2_row:?}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn fresh_spawn_still_snapshots_parent_workspace_not_another_child_tree() {
    let mut f = fixture("fresh-spawn");
    std::fs::write(f.workspace.join("seed.txt"), "parent-seed").expect("seed file");
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let a = f
        .service
        .spawn(&parent, spawn_request("child A"))
        .await
        .expect("spawn A");
    let ga = next_gate(&mut f).await;
    assert_eq!(ga.info.instruction, "child A");
    ga.reply
        .send(reply(
            vec![("only-in-a.txt", "a-work")],
            ResultKind::Committed,
        ))
        .expect("release A");
    f.service
        .wait_evaluator(&a.task_id)
        .await
        .expect("A settled");

    let b = f
        .service
        .spawn(&parent, spawn_request("child B"))
        .await
        .expect("spawn B");
    let gb = next_gate(&mut f).await;
    assert_eq!(gb.info.instruction, "child B");
    assert_eq!(
        std::fs::read_to_string(gb.info.workspace_root.join("seed.txt")).expect("seed in B"),
        "parent-seed"
    );
    assert!(
        !gb.info.workspace_root.join("only-in-a.txt").exists(),
        "a fresh spawn must snapshot the parent tree, not inherit another child's unmerged tree"
    );
    assert_eq!(gb.info.out_txt_at_start, None);
    gb.reply
        .send(reply(Vec::new(), ResultKind::Committed))
        .expect("release B");
    f.service
        .wait_evaluator(&b.task_id)
        .await
        .expect("B settled");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn resumed_failed_isolated_child_continues_from_partial_workspace() {
    let mut f = fixture("failed-partial");
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 partial before failure"))
        .await
        .expect("spawn");

    let gen1 = next_gate(&mut f).await;
    gen1.reply
        .send(reply(
            vec![("partial.txt", "partial-v1")],
            ResultKind::Failed,
        ))
        .expect("release gen1 as failed");
    let gen1_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");
    assert_eq!(gen1_result.kind, ResultKind::Failed);

    f.service
        .resume_child(TURN, SESSION, &receipt.task_id, "gen2 finish partial work")
        .await
        .expect("resume a failed isolated child");
    let gen2 = next_gate(&mut f).await;
    assert_eq!(gen2.info.run_generation, 2);
    assert_eq!(
        gen2.info.partial_txt_at_start.as_deref(),
        Some("partial-v1"),
        "resumed failed child must see its own partial file, not an empty reset copy"
    );
    gen2.reply
        .send(reply(Vec::new(), ResultKind::Committed))
        .expect("release gen2");
    let gen2_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen2 settled");
    assert_eq!(gen2_result.kind, ResultKind::Committed);
    assert!(
        gen2_result
            .changed_paths
            .iter()
            .any(|change| change.path == "partial.txt"),
        "untouched gen1 partial file must still be in cumulative changed_paths: {:?}",
        gen2_result.changed_paths
    );

    merge_current(&f).await;
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("partial.txt")).expect("merged partial"),
        "partial-v1"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn resumed_cancelled_isolated_child_continues_from_partial_workspace() {
    let mut f = fixture("cancelled-partial");
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 cancelled mid-work"))
        .await
        .expect("spawn");

    let gen1 = next_gate(&mut f).await;
    std::fs::write(
        gen1.info.workspace_root.join("partial.txt"),
        "before-cancel",
    )
    .expect("partial write before cancel");
    let _keep_gate_open = gen1.reply;
    f.service
        .cancel_child(TURN, SESSION, &receipt.task_id, "test stop child")
        .await
        .expect("cancel_child call");
    let gen1_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("cancelled gen1 settled");
    assert_eq!(gen1_result.kind, ResultKind::Cancelled);

    f.service
        .resume_child(TURN, SESSION, &receipt.task_id, "gen2 after cancel")
        .await
        .expect("resume a cancelled isolated child");
    let gen2 = next_gate(&mut f).await;
    assert_eq!(gen2.info.run_generation, 2);
    assert_eq!(
        gen2.info.partial_txt_at_start.as_deref(),
        Some("before-cancel"),
        "resumed cancelled child must see partial bytes it wrote before the cancel"
    );
    gen2.reply
        .send(reply(Vec::new(), ResultKind::Committed))
        .expect("release gen2");
    let gen2_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen2 settled");
    assert!(
        gen2_result
            .changed_paths
            .iter()
            .any(|change| change.path == "partial.txt"),
        "partial file from cancelled run must be in cumulative changed_paths: {:?}",
        gen2_result.changed_paths
    );

    merge_current(&f).await;
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("partial.txt")).expect("merged partial"),
        "before-cancel"
    );
}

async fn assert_resume_fails_without_running_on_missing_seed(f: &mut Fixture, task_id: &str) {
    let (notify_tx, mut notify_rx) = tokio::sync::watch::channel(0u64);
    f.service.observe_changes(Arc::new(move || {
        notify_tx.send_modify(|n| *n = n.saturating_add(1));
    }));
    let rx = &mut f.rx;
    let service = &f.service;
    let outcome = tokio::time::timeout(Duration::from_secs(20), async {
        tokio::select! {
            biased;
            gate = rx.recv() => {
                if let Some(gate) = gate {
                    let _ = gate.reply.send(reply(
                        vec![("started-unexpectedly.txt", "unexpected")],
                        ResultKind::Committed,
                    ));
                    panic!(
                        "resume must not start the runner when its direct previous workspace is missing (runner saw workspace {})",
                        gate.info.workspace_root.display()
                    );
                }
                panic!("gate channel closed before failed settlement");
            }
            result = async {
                loop {
                    if let Some(result) = service.read(task_id) {
                        if result.result_revision == 2 {
                            break result;
                        }
                    }
                    if notify_rx.changed().await.is_err() {
                        panic!("change observer dropped before failed settlement");
                    }
                }
            } => result,
        }
    })
    .await
    .expect("failed settlement completes within the guard timeout");
    assert_eq!(outcome.kind, ResultKind::Failed);
    assert!(
        outcome.summary.contains("snapshot could not be taken")
            && outcome.summary.contains("previous generation workspace"),
        "summary must name the snapshot/previous-workspace failure, got: {}",
        outcome.summary
    );
    assert!(f.rx.try_recv().is_err(), "no further child run may start");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn resume_missing_direct_gen1_workspace_fails_without_parent_fallback() {
    let mut f = fixture_with_cap("missing-gen1-seed", 1);
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 write unmerged out.txt"))
        .await
        .expect("spawn gen1");
    let gen1 = next_gate(&mut f).await;
    let gen1_dir = gen1.info.workspace_root.clone();
    gen1.reply
        .send(reply(
            vec![("out.txt", "v1-only-here")],
            ResultKind::Committed,
        ))
        .expect("release gen1");
    f.service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");

    let blocker = f
        .service
        .spawn(
            &parent,
            SpawnRequest {
                workspace_mode: WorkspaceMode::ReadOnly,
                ..spawn_request("blocker holds the only slot")
            },
        )
        .await
        .expect("spawn blocker");
    let blocker_gate = next_gate(&mut f).await;
    assert_eq!(blocker_gate.info.instruction, "blocker holds the only slot");

    let resume = f
        .service
        .resume_child(TURN, SESSION, &receipt.task_id, "gen2 must not run")
        .await
        .expect("resume accepted into queue");
    assert_eq!(resume.status, "queued", "{resume:?}");

    std::fs::remove_dir_all(&gen1_dir).expect("delete direct previous workspace before admission");
    assert!(!gen1_dir.exists());

    blocker_gate
        .reply
        .send(reply(Vec::new(), ResultKind::Committed))
        .expect("release blocker to free the slot");
    f.service
        .wait_evaluator(&blocker.task_id)
        .await
        .expect("blocker settled");

    assert_resume_fails_without_running_on_missing_seed(&mut f, &receipt.task_id).await;

    let rows = f.store.task_results(TURN).expect("result rows");
    let rev2_row = rows
        .iter()
        .find(|row| row.task_id == receipt.task_id && row.result_revision == 2)
        .expect("durable gen2 result row");
    assert_eq!(rev2_row.kind, "failed");
    assert!(rev2_row.merge_committed_at.is_none() && rev2_row.consumed_at.is_none());
    assert!(
        !f.workspace.join("out.txt").exists(),
        "failed resume must not merge anything from a fallback parent tree into parent workspace"
    );
    assert!(!f.workspace.join("started-unexpectedly.txt").exists());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn resume_missing_direct_gen2_workspace_does_not_fall_back_to_earlier_gen1() {
    let mut f = fixture_with_cap("missing-gen2-seed", 1);
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 write v1"))
        .await
        .expect("spawn gen1");
    let gen1 = next_gate(&mut f).await;
    let gen1_dir = gen1.info.workspace_root.clone();
    gen1.reply
        .send(reply(
            vec![("out.txt", "v1-content")],
            ResultKind::Committed,
        ))
        .expect("release gen1");
    f.service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");

    f.service
        .resume_child(TURN, SESSION, &receipt.task_id, "gen2 write v2")
        .await
        .expect("resume gen2");
    let gen2 = next_gate(&mut f).await;
    let gen2_dir = gen2.info.workspace_root.clone();
    assert_ne!(gen2_dir, gen1_dir);
    gen2.reply
        .send(reply(
            vec![("out.txt", "v2-content")],
            ResultKind::Committed,
        ))
        .expect("release gen2");
    let gen2_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen2 settled");
    assert_eq!(gen2_result.result_revision, 2);
    assert!(gen2_dir.join("out.txt").exists());

    let blocker = f
        .service
        .spawn(
            &parent,
            SpawnRequest {
                workspace_mode: WorkspaceMode::ReadOnly,
                ..spawn_request("blocker for gen3")
            },
        )
        .await
        .expect("spawn blocker");
    let blocker_gate = next_gate(&mut f).await;
    assert_eq!(blocker_gate.info.instruction, "blocker for gen3");

    let resume3 = f
        .service
        .resume_child(
            TURN,
            SESSION,
            &receipt.task_id,
            "gen3 must not use gen1 or parent",
        )
        .await
        .expect("resume gen3 queued");
    assert_eq!(resume3.status, "queued", "{resume3:?}");

    std::fs::remove_dir_all(&gen2_dir).expect("delete only direct previous generation directory");
    assert!(
        gen1_dir.join("out.txt").exists(),
        "gen1 directory still exists as a trap"
    );

    blocker_gate
        .reply
        .send(reply(Vec::new(), ResultKind::Committed))
        .expect("release blocker");
    f.service
        .wait_evaluator(&blocker.task_id)
        .await
        .expect("blocker settled");

    // gen3 settles at result_revision == 3 (run_generation == 3).
    let (notify_tx, mut notify_rx) = tokio::sync::watch::channel(0u64);
    f.service.observe_changes(Arc::new(move || {
        notify_tx.send_modify(|n| *n = n.saturating_add(1));
    }));
    let rx = &mut f.rx;
    let service = &f.service;
    let task_id = receipt.task_id.as_str();
    let outcome = tokio::time::timeout(Duration::from_secs(20), async {
        tokio::select! {
            biased;
            gate = rx.recv() => {
                if let Some(gate) = gate {
                    let _ = gate.reply.send(reply(Vec::new(), ResultKind::Committed));
                    panic!(
                        "gen3 must not fall back to gen1 workspace when direct gen2 dir is missing: runner saw out.txt={:?}",
                        gate.info.out_txt_at_start
                    );
                }
                panic!("gate channel closed before gen3 failed settlement");
            }
            result = async {
                loop {
                    if let Some(result) = service.read(task_id) {
                        if result.result_revision == 3 {
                            break result;
                        }
                    }
                    if notify_rx.changed().await.is_err() {
                        panic!("observer dropped before gen3 settlement");
                    }
                }
            } => result,
        }
    })
    .await
    .expect("gen3 failed settlement completes");
    assert_eq!(outcome.kind, ResultKind::Failed);
    assert!(
        outcome.summary.contains("snapshot could not be taken")
            && outcome.summary.contains("previous generation workspace"),
        "gen3 failure summary: {}",
        outcome.summary
    );
    assert!(f.rx.try_recv().is_err());
    assert_eq!(
        std::fs::read_to_string(gen1_dir.join("out.txt")).expect("gen1 untouched"),
        "v1-content"
    );
    assert!(
        !f.workspace.join("out.txt").exists(),
        "neither gen1 fallback nor parent tree produced a merge into parent workspace"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn resume_preserves_parent_only_changes_without_fabricated_rollback_or_delete() {
    let mut f = fixture("p1-1-parent-changes");
    std::fs::write(f.workspace.join("shared.txt"), "v0").expect("seed shared.txt");
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 writes out.txt"))
        .await
        .expect("spawn gen1");
    let gen1 = next_gate(&mut f).await;
    gen1.reply
        .send(reply(vec![("out.txt", "child-v1")], ResultKind::Committed))
        .expect("release gen1");
    let gen1_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");
    let gen1_base_digest = gen1_result.base_digest.clone();

    // Parent makes legitimate edits of its own between gen1 and gen2 admission.
    std::fs::write(f.workspace.join("shared.txt"), "v1-parent")
        .expect("parent modifies shared.txt");
    std::fs::write(f.workspace.join("new.txt"), "new-in-parent").expect("parent adds new.txt");

    f.service
        .resume_child(TURN, SESSION, &receipt.task_id, "gen2 only writes extra")
        .await
        .expect("resume gen2");
    let gen2 = next_gate(&mut f).await;
    gen2.reply
        .send(reply(
            vec![("extra.txt", "extra-v2")],
            ResultKind::Committed,
        ))
        .expect("release gen2");
    let gen2_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen2 settled");

    merge_current(&f).await;

    assert_eq!(
        std::fs::read_to_string(f.workspace.join("shared.txt")).expect("shared.txt must survive"),
        "v1-parent",
        "merge must not roll back a parent-only change to gen1's stale base content"
    );
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("new.txt")).expect("new.txt must not be deleted"),
        "new-in-parent",
        "merge must not fabricate a child deletion of a parent-only new file"
    );
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("out.txt")).expect("out.txt merged"),
        "child-v1"
    );
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("extra.txt")).expect("extra.txt merged"),
        "extra-v2"
    );
    let mut changed: Vec<&str> = gen2_result
        .changed_paths
        .iter()
        .map(|change| change.path.as_str())
        .collect();
    changed.sort_unstable();
    assert_eq!(
        changed,
        vec!["extra.txt", "out.txt"],
        "changed_paths must be the child lineage's real cumulative changes only, not parent-only edits"
    );
    assert_eq!(
        gen2_result.base_digest, gen1_base_digest,
        "gen2 base_digest must be the lineage's original parent base, not today's parent tree"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn resume_still_blocks_with_stale_base_conflict_when_child_and_parent_both_touch_file() {
    let mut f = fixture("p1-1-real-conflict");
    std::fs::write(f.workspace.join("shared.txt"), "v0").expect("seed shared.txt");
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 edits shared.txt"))
        .await
        .expect("spawn gen1");
    let gen1 = next_gate(&mut f).await;
    gen1.reply
        .send(reply(
            vec![("shared.txt", "child-edit")],
            ResultKind::Committed,
        ))
        .expect("release gen1");
    let gen1_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");
    assert_eq!(gen1_result.kind, ResultKind::Committed);

    std::fs::write(f.workspace.join("shared.txt"), "v1-parent").expect("parent also edits shared");

    f.service
        .resume_child(
            TURN,
            SESSION,
            &receipt.task_id,
            "gen2 adds extra, keeps gen1 shared edit",
        )
        .await
        .expect("resume gen2");
    let gen2 = next_gate(&mut f).await;
    gen2.reply
        .send(reply(
            vec![("extra.txt", "extra-only")],
            ResultKind::Committed,
        ))
        .expect("release gen2");
    let gen2_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen2 settled");
    let shared_change = gen2_result
        .changed_paths
        .iter()
        .find(|change| change.path == "shared.txt")
        .expect("inherited child edit to shared.txt is part of cumulative changed_paths");
    assert_eq!(
        shared_change.before_sha.as_deref(),
        Some(pet_kernel::canonical::sha256_digest(b"v0").as_str()),
        "before_sha must be the lineage base preimage sha(v0), not today's parent sha"
    );

    let proposal = f
        .service
        .prepare_merge(&identity())
        .await
        .expect("merge readiness")
        .expect("merge proposal exists");
    assert!(
        !proposal.conflicts.is_empty()
            && proposal
                .conflicts
                .iter()
                .any(|conflict| conflict.to_string().contains("shared.txt")),
        "expected StaleBase conflict on shared.txt rather than silent overwrite, got conflicts={:?}",
        proposal.conflicts
    );
    let execution = f.service.commit_merge(&identity(), &proposal.digest);
    assert_ne!(
        execution.outcome,
        Outcome::Succeeded,
        "conflicted merge must not commit over parent bytes"
    );
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("shared.txt")).expect("parent shared.txt"),
        "v1-parent",
        "conflict protection must keep parent's newer bytes"
    );
    assert!(!f.workspace.join("extra.txt").exists());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn never_started_gen1_queue_cancel_then_gen2_budget_start_failure_then_gen3_recovers() {
    let mut f = fixture_with_cap("p1-2-never-started-recovery", 1);
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);

    let blocker = f
        .service
        .spawn(
            &parent,
            SpawnRequest {
                workspace_mode: WorkspaceMode::ReadOnly,
                ..spawn_request("blocker before gen1")
            },
        )
        .await
        .expect("spawn blocker");
    let blocker_gate = next_gate(&mut f).await;

    let gen1_spawn = f
        .service
        .spawn(&parent, spawn_request("T gen1 never starts"))
        .await
        .expect("spawn T queued");
    assert_eq!(gen1_spawn.status, "queued", "{gen1_spawn:?}");
    f.service
        .cancel_child(
            TURN,
            SESSION,
            &gen1_spawn.task_id,
            "cancel never-started gen1",
        )
        .await
        .expect("cancel queued gen1");
    let gen1_result = f
        .service
        .read(&gen1_spawn.task_id)
        .expect("gen1 cancelled result exists");
    assert_eq!(gen1_result.kind, ResultKind::Cancelled);
    assert_eq!(gen1_result.result_revision, 1);
    let task_dir = f
        .root
        .join("tasks")
        .join(gen1_spawn.task_id.replace(':', "_"));
    assert!(
        !task_dir.join("workspace").exists(),
        "never-started queued gen1 must not leave a workspace directory"
    );

    blocker_gate
        .reply
        .send(reply(Vec::new(), ResultKind::Committed))
        .expect("release blocker");
    f.service
        .wait_evaluator(&blocker.task_id)
        .await
        .expect("blocker settled");

    let pool = f.service.pool(TURN).expect("parent pool");
    let available = pool
        .lock()
        .expect("pool lock")
        .available()
        .expect("bounded pool has available budget");
    pool.lock()
        .expect("pool lock")
        .reserve("budget-blocker", available)
        .expect("reserve all remaining pool budget");

    let gen2_resume = f
        .service
        .resume_child(
            TURN,
            SESSION,
            &gen1_spawn.task_id,
            "T gen2 budget start failure",
        )
        .await;
    assert!(
        gen2_resume.is_err(),
        "gen2 budget reservation must fail admission before starting runner"
    );
    let gen2_result = f
        .service
        .read(&gen1_spawn.task_id)
        .expect("gen2 failed result recorded");
    assert_eq!(gen2_result.result_revision, 2);
    assert_eq!(gen2_result.kind, ResultKind::Failed);
    assert!(gen2_result.summary.contains("request pool"));
    assert!(
        !task_dir.join("workspace-g2").exists(),
        "budget-refused pre-launch gen2 must not leave workspace-g2"
    );
    assert!(
        f.rx.try_recv().is_err(),
        "gen2 runner must never have started"
    );

    pool.lock().expect("pool lock").refund("budget-blocker");

    let gen3_resume = f
        .service
        .resume_child(TURN, SESSION, &gen1_spawn.task_id, "T gen3 must recover")
        .await
        .expect("gen3 resume must succeed after never-started gen1 cancel and gen2 start failure");
    assert_eq!(gen3_resume.status, "running", "{gen3_resume:?}");

    let gen3 = next_gate(&mut f).await;
    assert_eq!(gen3.info.instruction, "T gen3 must recover");
    assert_eq!(gen3.info.run_generation, 3);
    gen3.reply
        .send(reply(
            vec![("recovered.txt", "gen3-recovered")],
            ResultKind::Committed,
        ))
        .expect("release gen3");
    let gen3_result = f
        .service
        .wait_evaluator(&gen1_spawn.task_id)
        .await
        .expect("gen3 settled");
    assert_eq!(gen3_result.kind, ResultKind::Committed);
    assert_eq!(gen3_result.result_revision, 3);

    merge_current(&f).await;
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("recovered.txt")).expect("recovered file merged"),
        "gen3-recovered"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn started_gen1_then_gen2_queued_cancel_and_gen3_start_failure_then_gen4_inherits_gen1() {
    let mut f = fixture_with_cap("p1-2-started-lineage-repeated-failures", 1);
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 real started run"))
        .await
        .expect("spawn gen1");
    let gen1 = next_gate(&mut f).await;
    let gen1_dir = gen1.info.workspace_root.clone();
    let task_dir = gen1_dir.parent().expect("task dir").to_path_buf();
    gen1.reply
        .send(reply(
            vec![("out.txt", "gen1-bytes")],
            ResultKind::Committed,
        ))
        .expect("release gen1");
    let gen1_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");
    let gen1_base_digest = gen1_result.base_digest;

    let blocker = f
        .service
        .spawn(
            &parent,
            SpawnRequest {
                workspace_mode: WorkspaceMode::ReadOnly,
                ..spawn_request("blocker for gen2 queue")
            },
        )
        .await
        .expect("spawn blocker");
    let blocker_gate = next_gate(&mut f).await;

    let gen2_resume = f
        .service
        .resume_child(
            TURN,
            SESSION,
            &receipt.task_id,
            "gen2 cancelled while queued",
        )
        .await
        .expect("resume gen2 queued");
    assert_eq!(gen2_resume.status, "queued", "{gen2_resume:?}");
    f.service
        .cancel_child(TURN, SESSION, &receipt.task_id, "cancel queued gen2")
        .await
        .expect("cancel queued gen2");
    let gen2_result = f
        .service
        .read(&receipt.task_id)
        .expect("gen2 cancelled result");
    assert_eq!(gen2_result.result_revision, 2);
    assert_eq!(gen2_result.kind, ResultKind::Cancelled);
    assert!(!task_dir.join("workspace-g2").exists());

    blocker_gate
        .reply
        .send(reply(Vec::new(), ResultKind::Committed))
        .expect("release blocker");
    f.service
        .wait_evaluator(&blocker.task_id)
        .await
        .expect("blocker settled");

    let pool = f.service.pool(TURN).expect("parent pool");
    let available = pool
        .lock()
        .expect("pool lock")
        .available()
        .expect("bounded pool");
    pool.lock()
        .expect("pool lock")
        .reserve("budget-blocker", available)
        .expect("reserve all pool budget");

    let gen3_resume = f
        .service
        .resume_child(TURN, SESSION, &receipt.task_id, "gen3 budget start failure")
        .await;
    assert!(
        gen3_resume.is_err(),
        "gen3 must fail budget admission pre-launch"
    );
    let gen3_result = f
        .service
        .read(&receipt.task_id)
        .expect("gen3 failed result");
    assert_eq!(gen3_result.result_revision, 3);
    assert_eq!(gen3_result.kind, ResultKind::Failed);
    assert!(!task_dir.join("workspace-g3").exists());
    assert!(
        f.rx.try_recv().is_err(),
        "neither failed gen2 nor gen3 runner started"
    );

    pool.lock().expect("pool lock").refund("budget-blocker");

    let gen4_resume = f
        .service
        .resume_child(
            TURN,
            SESSION,
            &receipt.task_id,
            "gen4 inherits gen1 after failures",
        )
        .await
        .expect("gen4 resume must inherit gen1 after two different pre-launch failures");
    assert_eq!(gen4_resume.status, "running", "{gen4_resume:?}");

    let gen4 = next_gate(&mut f).await;
    assert_eq!(gen4.info.run_generation, 4);
    assert_eq!(
        gen4.info.workspace_root,
        task_dir.join("workspace-g4"),
        "gen4 writes into its own generation directory workspace-g4"
    );
    assert_eq!(
        gen4.info.out_txt_at_start.as_deref(),
        Some("gen1-bytes"),
        "gen4 must inherit the most recent ACTUALLY STARTED generation (gen1), not missing gen3"
    );
    assert_eq!(
        gen4.info.base_digest, gen1_base_digest,
        "lineage base stays gen1's original parent base across failed generations"
    );
    gen4.reply
        .send(reply(
            vec![("out.txt", "gen4-updated")],
            ResultKind::Committed,
        ))
        .expect("release gen4");
    let gen4_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen4 settled");
    assert_eq!(gen4_result.result_revision, 4);
    let out_change = gen4_result
        .changed_paths
        .iter()
        .find(|change| change.path == "out.txt")
        .expect("out.txt in cumulative changed_paths");
    assert_eq!(
        out_change.before_sha, None,
        "out.txt is added relative to lineage base"
    );

    merge_current(&f).await;
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("out.txt")).expect("merged out.txt"),
        "gen4-updated"
    );
}

fn publish_parent_answer(fixture: &Fixture, label: &str) {
    let id = identity();
    let written = fixture
        .store
        .append_events(vec![pet_store::NewEvent::new(
            format!("event:{label}"),
            pet_kernel::event::Category::ModelMessage,
            &id,
            json!({
                "requestId": format!("request:{label}"),
                "providerId": "loopback",
                "modelId": "main-model",
                "finishReason": "stop",
                "blocks": [{"kind": "text", "text": "parent answered another round"}],
            }),
        )])
        .expect("parent answer appended");
    let through = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    fixture
        .store
        .publish_through(&id.session_id, &id.branch_id, through)
        .expect("parent answer published");
}

fn mark_accepted(fixture: &Fixture, task_id: &str, revision: u64) {
    fixture
        .store
        .task_mark_context_accepted(task_id, revision, &pet_kernel::time::now_rfc3339_millis())
        .expect("result marked context-accepted");
}

async fn merge_gen1_and_release_delivery_seal(
    fixture: &Fixture,
    task_id: &str,
    answer_label: &str,
) {
    mark_accepted(fixture, task_id, 1);
    merge_current(fixture).await;
    fixture
        .store
        .record_turn_start(&identity(), TURN, None)
        .expect("turn route recorded");
    publish_parent_answer(fixture, answer_label);
}

async fn prepare_and_commit_gen2_without_stale_base(fixture: &Fixture, task_id: &str) {
    mark_accepted(fixture, task_id, 2);
    let proposal = fixture
        .service
        .prepare_merge(&identity())
        .await
        .expect("gen2 merge readiness")
        .expect("gen2 merge proposal exists");
    assert!(
        proposal.conflicts.is_empty(),
        "parent bytes already equal to child after_sha must not be reported as StaleBase: {:?}",
        proposal.conflicts
    );
    let execution = fixture.service.commit_merge(&identity(), &proposal.digest);
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "gen2 merge failed: {:?} {:?}",
        execution.summary,
        execution.details
    );
    let rows = fixture.store.task_results(TURN).expect("durable results");
    let gen2_row = rows
        .iter()
        .find(|row| row.task_id == task_id && row.result_revision == 2)
        .expect("gen2 result row");
    assert!(
        gen2_row.merge_committed_at.is_some(),
        "merge_committed_at must still be recorded by the merge itself: {gen2_row:?}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn merged_gen1_added_file_then_resume_gen2_merges_extra_without_false_stale_base() {
    let mut f = fixture("p1a-add-merged-resume");
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 writes out.txt"))
        .await
        .expect("spawn gen1");
    let gen1 = next_gate(&mut f).await;
    gen1.reply
        .send(reply(vec![("out.txt", "child-v1")], ResultKind::Committed))
        .expect("release gen1");
    let gen1_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");
    assert_eq!(gen1_result.result_revision, 1);

    merge_gen1_and_release_delivery_seal(&f, &receipt.task_id, "p1a-add-after-gen1").await;
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("out.txt")).expect("gen1 out.txt merged"),
        "child-v1"
    );
    let rows = f.store.task_results(TURN).expect("gen1 rows");
    assert!(rows
        .iter()
        .any(|row| row.result_revision == 1 && row.merge_committed_at.is_some()));

    f.service
        .resume_child(
            TURN,
            SESSION,
            &receipt.task_id,
            "gen2 only writes extra.txt",
        )
        .await
        .expect("resume gen2 after gen1 merged");
    let gen2 = next_gate(&mut f).await;
    assert_eq!(gen2.info.run_generation, 2);
    assert_eq!(gen2.info.out_txt_at_start.as_deref(), Some("child-v1"));
    assert!(
        !gen2.info.out_txt_in_base,
        "ctx.base must stay the lineage's original B1 (without out.txt)"
    );
    gen2.reply
        .send(reply(
            vec![("extra.txt", "extra-v2")],
            ResultKind::Committed,
        ))
        .expect("release gen2");
    let gen2_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen2 settled");
    let out_change = gen2_result
        .changed_paths
        .iter()
        .find(|change| change.path == "out.txt")
        .expect("cumulative diff still lists gen1's out.txt");
    assert_eq!(out_change.before_sha, None);
    assert_eq!(
        out_change.after_sha.as_deref(),
        Some(pet_kernel::canonical::sha256_digest(b"child-v1").as_str())
    );

    prepare_and_commit_gen2_without_stale_base(&f, &receipt.task_id).await;
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("out.txt")).expect("out.txt still present"),
        "child-v1"
    );
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("extra.txt")).expect("extra.txt merged"),
        "extra-v2"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn merged_gen1_modified_old_file_then_resume_gen2_same_bytes_not_false_conflict() {
    let mut f = fixture("p1a-modify-merged-resume");
    std::fs::write(f.workspace.join("doc.txt"), "b1-old").expect("seed doc.txt in B1");
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 edits existing doc.txt"))
        .await
        .expect("spawn gen1");
    let gen1 = next_gate(&mut f).await;
    gen1.reply
        .send(reply(
            vec![("doc.txt", "child-edited")],
            ResultKind::Committed,
        ))
        .expect("release gen1");
    f.service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");

    merge_gen1_and_release_delivery_seal(&f, &receipt.task_id, "p1a-mod-after-gen1").await;
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("doc.txt")).expect("gen1 doc.txt merged"),
        "child-edited"
    );

    f.service
        .resume_child(TURN, SESSION, &receipt.task_id, "gen2 adds notes.txt only")
        .await
        .expect("resume gen2");
    let gen2 = next_gate(&mut f).await;
    assert_eq!(
        std::fs::read_to_string(gen2.info.workspace_root.join("doc.txt"))
            .expect("read doc.txt in gen2 workspace"),
        "child-edited",
        "gen2 workspace inherits gen1's merged edit from gen1 directory"
    );
    gen2.reply
        .send(reply(
            vec![("notes.txt", "gen2-notes")],
            ResultKind::Committed,
        ))
        .expect("release gen2");
    let gen2_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen2 settled");
    let doc_change = gen2_result
        .changed_paths
        .iter()
        .find(|change| change.path == "doc.txt")
        .expect("cumulative diff lists doc.txt");
    assert_eq!(
        doc_change.before_sha.as_deref(),
        Some(pet_kernel::canonical::sha256_digest(b"b1-old").as_str()),
        "before_sha stays the B1 preimage sha, not parent current sha"
    );
    assert_eq!(
        doc_change.after_sha.as_deref(),
        Some(pet_kernel::canonical::sha256_digest(b"child-edited").as_str())
    );

    prepare_and_commit_gen2_without_stale_base(&f, &receipt.task_id).await;
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("doc.txt")).expect("doc.txt unchanged"),
        "child-edited"
    );
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("notes.txt")).expect("notes.txt merged"),
        "gen2-notes"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn parent_diverged_from_both_before_and_after_still_stale_base_keeps_parent_bytes() {
    let mut f = fixture("p1a-real-divergence");
    std::fs::write(f.workspace.join("shared.txt"), "b1-base").expect("seed shared.txt");
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 edits shared.txt"))
        .await
        .expect("spawn gen1");
    let gen1 = next_gate(&mut f).await;
    gen1.reply
        .send(reply(
            vec![("shared.txt", "child-v1")],
            ResultKind::Committed,
        ))
        .expect("release gen1");
    f.service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");
    merge_gen1_and_release_delivery_seal(&f, &receipt.task_id, "p1a-div-after-gen1").await;

    f.service
        .resume_child(TURN, SESSION, &receipt.task_id, "gen2 writes extra.txt")
        .await
        .expect("resume gen2");
    let gen2 = next_gate(&mut f).await;
    gen2.reply
        .send(reply(
            vec![("extra.txt", "gen2-extra")],
            ResultKind::Committed,
        ))
        .expect("release gen2");
    f.service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen2 settled");

    std::fs::write(f.workspace.join("shared.txt"), "parent-third-version")
        .expect("parent moves shared.txt to a third version");

    mark_accepted(&f, &receipt.task_id, 2);
    let proposal = f
        .service
        .prepare_merge(&identity())
        .await
        .expect("merge readiness")
        .expect("merge proposal exists");
    assert!(
        proposal.conflicts.iter().any(|conflict| {
            let text = conflict.to_string();
            text.contains("shared.txt") && text.contains("stale_base")
        }),
        "current != before_sha && current != after_sha must still be StaleBase, got {:?}",
        proposal.conflicts
    );
    let execution = f.service.commit_merge(&identity(), &proposal.digest);
    assert_ne!(
        execution.outcome,
        Outcome::Succeeded,
        "real divergence must refuse commit"
    );
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("shared.txt")).expect("parent shared.txt"),
        "parent-third-version",
        "conflicting merge must not overwrite parent bytes"
    );
    assert!(
        !f.workspace.join("extra.txt").exists(),
        "batch atomicity keeps extra.txt out when shared.txt conflicts"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn merged_gen1_deletion_resume_gen2_double_delete_is_idempotent() {
    let mut f = fixture("p1a-double-delete");
    std::fs::write(f.workspace.join("doomed.txt"), "delete-me").expect("seed doomed.txt");
    let parent = ParentScope::turn(TURN, SESSION, &f.workspace, 32);
    let receipt = f
        .service
        .spawn(&parent, spawn_request("gen1 deletes doomed.txt"))
        .await
        .expect("spawn gen1");
    let gen1 = next_gate(&mut f).await;
    gen1.reply
        .send(GateReply {
            writes: Vec::new(),
            deletes: vec!["doomed.txt"],
            kind: ResultKind::Committed,
            summary: "deleted doomed.txt",
        })
        .expect("release gen1");
    f.service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");

    merge_gen1_and_release_delivery_seal(&f, &receipt.task_id, "p1a-del-after-gen1").await;
    assert!(
        !f.workspace.join("doomed.txt").exists(),
        "gen1 deletion merged into parent"
    );

    f.service
        .resume_child(TURN, SESSION, &receipt.task_id, "gen2 writes after.txt")
        .await
        .expect("resume gen2");
    let gen2 = next_gate(&mut f).await;
    assert!(!gen2.info.workspace_root.join("doomed.txt").exists());
    gen2.reply
        .send(reply(
            vec![("after.txt", "after-delete")],
            ResultKind::Committed,
        ))
        .expect("release gen2");
    let gen2_result = f
        .service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen2 settled");
    let del_change = gen2_result
        .changed_paths
        .iter()
        .find(|change| change.path == "doomed.txt")
        .expect("cumulative diff still lists doomed.txt deletion");
    assert_eq!(
        del_change.before_sha.as_deref(),
        Some(pet_kernel::canonical::sha256_digest(b"delete-me").as_str())
    );
    assert_eq!(del_change.after_sha, None);

    prepare_and_commit_gen2_without_stale_base(&f, &receipt.task_id).await;
    assert!(
        !f.workspace.join("doomed.txt").exists(),
        "double delete must leave the file absent"
    );
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("after.txt")).expect("after.txt merged"),
        "after-delete"
    );
}

#[test]
fn plan_merge_still_conflicts_when_two_children_have_different_after_sha() {
    use pet_harness::tasks::model::ChangeKind;
    use pet_harness::tasks::{
        plan_merge, ChildMergeInput, ConflictKind, MergeOutcome, ParentChanges,
    };

    let sha = |text: &str| pet_kernel::canonical::sha256_digest(text.as_bytes());
    let child = |task_id: &str, after: &str| ChildMergeInput {
        task_id: task_id.to_string(),
        result_ref: format!("result:{task_id}"),
        base_digest: "base-digest".to_string(),
        changed: vec![pet_harness::tasks::ChangedPath {
            path: "shared.txt".to_string(),
            before_sha: Some(sha("v0")),
            after_sha: Some(sha(after)),
            kind: ChangeKind::Modified,
        }],
        kind: ResultKind::Committed,
        verification_state: VerificationState::Unverified,
    };
    let a = child("task-a", "after-a");
    let b = child("task-b", "after-b");

    let no_parent_changes = ParentChanges {
        base_digest: "base-digest".to_string(),
        changed: Vec::new(),
    };
    let plan = plan_merge(&[a.clone(), b.clone()], &no_parent_changes);
    let conflicts = plan.conflicts();
    assert_eq!(
        conflicts.len(),
        1,
        "different child after_sha must conflict"
    );
    assert_eq!(conflicts[0].kind, ConflictKind::DivergentContent);
    assert_eq!(conflicts[0].path, "shared.txt");

    let both_parent_changed = ParentChanges {
        base_digest: "base-digest".to_string(),
        changed: vec![pet_harness::tasks::ChangedPath {
            path: "shared.txt".to_string(),
            before_sha: Some(sha("v0")),
            after_sha: Some(sha("after-a")),
            kind: ChangeKind::Modified,
        }],
    };
    let stale_plan = plan_merge(&[a, b], &both_parent_changed);
    assert!(
        stale_plan
            .conflicts()
            .iter()
            .any(|conflict| conflict.kind == ConflictKind::StaleBase),
        "parent divergence in parent_changes still yields StaleBase"
    );

    let deleting_child = ChildMergeInput {
        task_id: "task-del".to_string(),
        result_ref: "result:task-del".to_string(),
        base_digest: "base-digest".to_string(),
        changed: vec![pet_harness::tasks::ChangedPath {
            path: "gone.txt".to_string(),
            before_sha: Some(sha("old")),
            after_sha: None,
            kind: ChangeKind::Deleted,
        }],
        kind: ResultKind::Committed,
        verification_state: VerificationState::Unverified,
    };
    let parent_deleted = ParentChanges {
        base_digest: "base-digest".to_string(),
        changed: vec![pet_harness::tasks::ChangedPath {
            path: "gone.txt".to_string(),
            before_sha: Some(sha("old")),
            after_sha: None,
            kind: ChangeKind::Deleted,
        }],
    };
    let del_plan = plan_merge(&[deleting_child], &parent_deleted);
    assert!(del_plan.conflicts().is_empty());
    assert!(matches!(
        del_plan.outcomes.as_slice(),
        [MergeOutcome::Applied {
            after_sha: None,
            change: ChangeKind::Deleted,
            ..
        }]
    ));
}
