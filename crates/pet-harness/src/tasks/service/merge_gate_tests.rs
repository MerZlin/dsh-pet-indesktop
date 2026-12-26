use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use super::*;
use crate::tasks::{
    ChangedPath, ChildRunContext, ChildRunOutcome, ChildRunner, ResultKind, SpawnRequest,
    TaskBudget, TaskConfig, VerificationState, WorkspaceMode,
};
use pet_kernel::ports::BoxFut;
use pet_kernel::{CancelToken, Identity};
use pet_store::{Store, StoreOptions};

struct SealRunner {
    workspace: PathBuf,
}

impl ChildRunner for SealRunner {
    fn run(&self, ctx: ChildRunContext, _: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            let destination = ctx.workspace_root.join("seal.txt");
            std::fs::write(&destination, b"seal-bytes").expect("child write");
            let after = pet_kernel::canonical::sha256_digest(b"seal-bytes");
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: "wrote seal.txt".to_string(),
                changed_paths: vec![ChangedPath::added("seal.txt".to_string(), after)],
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }

    fn workspace_root(&self) -> Option<PathBuf> {
        Some(self.workspace.clone())
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn explicit_merge_proposal_does_not_reform_or_overwrite_delivery_seal() {
    let root = std::env::temp_dir().join(format!(
        "pet-merge-gate-seal-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:seal",
        "instance:seal",
        1,
    ))
    .expect("store opens");
    let runner: Arc<dyn ChildRunner> = Arc::new(SealRunner {
        workspace: workspace.clone(),
    });
    let service =
        TaskService::new(TaskConfig::new(2), runner, root.join("tasks")).with_store(store);
    let turn = "turn:seal-gate";
    let parent = ParentScope::turn(turn, "session:seal", &workspace, 24);
    service
        .spawn(
            &parent,
            SpawnRequest {
                task: "write seal file".to_string(),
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
    let deadline = Instant::now() + Duration::from_secs(15);
    while service
        .list(turn)
        .iter()
        .any(|child| !child.phase.is_terminal())
    {
        assert!(Instant::now() < deadline, "child never settled");
        tokio::time::sleep(Duration::from_millis(5)).await;
    }

    let identity = Identity::new(
        "profile:seal",
        "instance:seal",
        1,
        "backend:local-harness",
        "session:seal",
        "branch:main",
    )
    .with_turn(turn);
    let readiness = service.merge_readiness(&identity).expect("readiness runs");
    let plan_digest = match readiness {
        MergeReadiness::Ready(Some(plan)) => plan.digest,
        other => panic!("expected Ready(Some), got {other:?}"),
    };

    let (seal_before, merge_before) = {
        let parents = service.parents.lock().expect("parents lock");
        let state = parents.get(turn).expect("parent state present");
        assert!(
            state.delivery.is_some(),
            "merge_readiness formed delivery seal"
        );
        (
            state
                .delivery
                .as_ref()
                .map(|candidate| (candidate.digest.clone(), candidate.answer.clone())),
            state.merge.as_ref().map(|plan| plan.digest.clone()),
        )
    };

    // Both omitted and explicit digests run through the side-effect-free gate.
    let via_empty = service
        .merge_proposal(&identity, "")
        .expect("omitted digest proposal ok");
    let via_explicit = service
        .merge_proposal(&identity, &plan_digest)
        .expect("explicit digest proposal ok");
    assert_eq!(via_empty.digest, plan_digest);
    assert_eq!(via_explicit.digest, plan_digest);

    {
        let parents = service.parents.lock().expect("parents lock");
        let state = parents.get(turn).expect("parent state still present");
        let seal_after = state
            .delivery
            .as_ref()
            .map(|candidate| (candidate.digest.clone(), candidate.answer.clone()));
        let merge_after = state.merge.as_ref().map(|plan| plan.digest.clone());
        assert_eq!(
            seal_after, seal_before,
            "delivery seal untouched by merge_proposal"
        );
        assert_eq!(
            merge_after, merge_before,
            "frozen state.merge untouched by merge_proposal (not re-frozen/replaced)"
        );
        assert_eq!(merge_after, Some(plan_digest));
    }

    let _ = std::fs::remove_dir_all(&root);
}
