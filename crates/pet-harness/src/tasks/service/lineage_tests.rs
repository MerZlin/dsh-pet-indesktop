//! Crate-internal fail-closed test for a started lineage whose stored base is missing.
//! Uses private `ChildSlot` fields directly so no production test hook or public API is added.

use super::*;
use crate::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use crate::tasks::model::{ChildIdentity, ResultKind, VerificationState, WorkspaceMode};
use pet_store::{Store, StoreOptions};
use serde_json::json;
use tokio::sync::{mpsc, oneshot};

struct GateItem {
    instruction: String,
    reply: oneshot::Sender<(&'static str, &'static str)>,
}

struct LineageRunner {
    tx: mpsc::UnboundedSender<GateItem>,
    started: Arc<std::sync::atomic::AtomicUsize>,
}

struct LineagePlan {
    tx: mpsc::UnboundedSender<GateItem>,
    started: Arc<std::sync::atomic::AtomicUsize>,
}

impl ChildPlan for LineagePlan {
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
        _cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        self.started
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        let tx = self.tx;
        Box::pin(async move {
            let (reply_tx, reply_rx) = oneshot::channel();
            if tx
                .send(GateItem {
                    instruction: ctx.instruction.clone(),
                    reply: reply_tx,
                })
                .is_err()
            {
                return ChildRunOutcome::failed("test gate closed");
            }
            match reply_rx.await {
                Ok((path, content)) => {
                    std::fs::write(ctx.workspace_root.join(path), content.as_bytes())
                        .expect("child write");
                    ChildRunOutcome {
                        kind: ResultKind::Committed,
                        summary: "wrote".to_string(),
                        changed_paths: TaskService::changes_of(&ctx, &ctx.workspace_root),
                        artifact_refs: Vec::new(),
                        verification_state: VerificationState::Unverified,
                    }
                }
                Err(_) => ChildRunOutcome::failed("test gate dropped"),
            }
        })
    }
}

impl ChildRunner for LineageRunner {
    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        Ok(Some(Box::new(LineagePlan {
            tx: self.tx.clone(),
            started: Arc::clone(&self.started),
        })))
    }

    fn run(&self, ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        self.pin(&ChildSpawnFacts::without_role())
            .unwrap()
            .unwrap()
            .into_run(ctx, cancel)
    }
}

fn seed_connections(store: &Store) {
    std::env::set_var(
        crate::provider_factory::credential_env_name("conn:main"),
        "test-key-lineage",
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
                mutation_id: format!("mutation:lt-{}", pet_kernel::time::now_epoch_millis()),
            },
            &LiveState::idle(),
        )
        .expect("patch runs")
    {
        PatchReply::Committed(_) => {}
        PatchReply::Conflict(_) => panic!("seed patch conflict"),
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn started_lineage_with_missing_lineage_base_fails_closed_without_runner_or_parent_writes() {
    let root = std::env::temp_dir().join(format!(
        "pet-lineage-missing-base-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:lineage-test",
        "instance:lineage-test",
        1,
    ))
    .expect("store opens");
    seed_connections(&store);

    let (tx, mut rx) = mpsc::unbounded_channel();
    let started = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let runner = Arc::new(LineageRunner {
        tx,
        started: Arc::clone(&started),
    });
    let service =
        TaskService::new(TaskConfig::new(2), runner, root.join("tasks")).with_store(store.clone());
    let parent = ParentScope::turn("turn:lt", "session:lt", workspace.clone(), 32);
    let receipt = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "gen1 writes out.txt".to_string(),
                workspace_mode: WorkspaceMode::IsolatedWrite,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(4),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawn gen1");
    let gate = tokio::time::timeout(std::time::Duration::from_secs(15), rx.recv())
        .await
        .expect("gen1 gate")
        .expect("gen1 item");
    assert_eq!(gate.instruction, "gen1 writes out.txt");
    gate.reply
        .send(("out.txt", "child-v1"))
        .expect("gen1 reply");
    let gen1_result = service
        .wait_evaluator(&receipt.task_id)
        .await
        .expect("gen1 settled");
    assert_eq!(gen1_result.kind, ResultKind::Committed);
    assert_eq!(started.load(std::sync::atomic::Ordering::SeqCst), 1);

    // Parent changes after gen1; a fallback to current parent tree would pull this file in.
    std::fs::write(workspace.join("parent-only.txt"), "parent-only-bytes").expect("parent marker");

    // Fault injection directly on private slot state: generation 1 has started (`runs == 1`),
    // but its `started_lineage` (base) record is corrupted to `None`.
    {
        let mut parents = service.parents.lock().expect("task state");
        let state = parents.get_mut("turn:lt").expect("parent state");
        let slot = state
            .children
            .get_mut(&receipt.task_id)
            .expect("child slot");
        assert_eq!(slot.runs, 1);
        assert!(slot.started_lineage.is_some());
        slot.started_lineage = None;
    }

    let resume = service
        .resume_child(
            "turn:lt",
            "session:lt",
            &receipt.task_id,
            "gen2 must fail closed",
        )
        .await;
    let reason = match resume {
        Err(TaskError::NotResumable { reason, .. }) => reason,
        other => panic!("expected fail-closed NotResumable before runner, got {other:?}"),
    };
    assert!(
        reason.contains("snapshot could not be taken") && reason.contains("lineage base"),
        "refusal reason must name the lineage base failure: {reason}"
    );

    assert_eq!(
        started.load(std::sync::atomic::Ordering::SeqCst),
        1,
        "gen2 runner must never have started"
    );
    assert!(rx.try_recv().is_err(), "no gen2 gate item was emitted");
    let result = service.read(&receipt.task_id).expect("settled gen2 result");
    assert_eq!(result.result_revision, 2);
    assert_eq!(result.kind, ResultKind::Failed);
    assert!(result.summary.contains("snapshot could not be taken"));

    let rows = store.task_results("turn:lt").expect("result rows");
    let rev2 = rows
        .iter()
        .find(|row| row.task_id == receipt.task_id && row.result_revision == 2)
        .expect("durable rev2 row");
    assert_eq!(rev2.kind, "failed");
    assert!(rev2.merge_committed_at.is_none() && rev2.consumed_at.is_none());

    assert!(
        !workspace.join("out.txt").exists(),
        "nothing from child or fallback may land in parent workspace"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("parent-only.txt")).expect("parent marker intact"),
        "parent-only-bytes"
    );
    let identity = pet_kernel::Identity::new(
        "profile:lineage-test",
        "instance:lineage-test",
        1,
        "backend:local-harness",
        "session:lt",
        "branch:main",
    )
    .with_turn("turn:lt");
    assert!(
        service
            .prepare_merge(&identity)
            .await
            .expect("merge readiness")
            .is_none(),
        "no failed-run result may produce a merge proposal"
    );
    let task_dir = root.join("tasks").join(receipt.task_id.replace(':', "_"));
    assert!(!task_dir.join("workspace-g2").exists());
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}
