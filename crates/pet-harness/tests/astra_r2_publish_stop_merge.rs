//! Round-2 regression: a parent Stop interleaving after the child's durable publication but
//! before the service finishes its in-memory tail must not skip the adopted result's merge.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::tasks::service::MergeReadiness;
use pet_harness::tasks::{
    ChildPlan, ChildRunContext, ChildRunOutcome, ChildRunner, ChildSpawnFacts, ParentScope,
    ResultKind, SpawnRequest, TaskBudget, TaskConfig, TaskService, VerificationState,
    WorkspaceMode,
};
use pet_kernel::failpoint;
use pet_kernel::ports::BoxFut;
use pet_kernel::{CancelToken, Identity};
use pet_store::{Store, StoreOptions};

const SESSION: &str = "session:parent";
const BRANCH: &str = "branch:main";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-astra-r2-merge-{label}-{}-{}",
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
        "profile:astra-r2-merge",
        "instance:astra-r2-merge",
        1,
    ))
    .expect("store opens")
}

fn identity_for(turn: &str) -> Identity {
    Identity::new(
        "profile:astra-r2-merge",
        "instance:astra-r2-merge",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(turn)
}

fn connections_document() -> Value {
    json!({
        "connections": [{
            "connectionId": "conn:main",
            "label": "主连接",
            "protocol": "openai_chat",
            "baseUrl": "http://127.0.0.1:9/v1",
            "credentialRef": "provider/main",
            "models": [{"id": "main-model", "facts": {
                "contextWindow": {"value": 131072, "source": "user"},
                "maxOutputTokens": {"value": 8192, "source": "user"},
                "toolCalling": {"state": "supported", "source": "user"}
            }}]
        }],
        "fishSchool": {"enabled": false, "roles": []},
    })
}

fn seed_connections(store: &Store, document: Value) {
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:main"),
        "test-key",
    );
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
                mutation_id: format!("mutation:astra-r2-{}", pet_kernel::time::now_epoch_millis()),
            },
            &LiveState::idle(),
        )
        .expect("patch runs")
    {
        PatchReply::Committed(_) => {}
        PatchReply::Conflict(_) => panic!("the seed patch conflicted"),
    }
}

struct HeldRunner {
    started: Arc<Mutex<Vec<String>>>,
    waiting: Arc<Mutex<std::collections::HashMap<String, tokio::sync::oneshot::Sender<()>>>>,
    write: Option<String>,
}

impl HeldRunner {
    fn writing(path: &str) -> Arc<HeldRunner> {
        Arc::new(HeldRunner {
            started: Arc::new(Mutex::new(Vec::new())),
            waiting: Arc::new(Mutex::new(std::collections::HashMap::new())),
            write: Some(path.to_string()),
        })
    }

    async fn wait_until_waiting(&self, instruction: &str) {
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if self
                .waiting
                .lock()
                .expect("waiting")
                .contains_key(instruction)
            {
                return;
            }
            assert!(
                Instant::now() < deadline,
                "`{instruction}` never started: {:?}",
                self.started.lock().expect("started")
            );
            tokio::task::yield_now().await;
        }
    }

    async fn release(&self, instruction: &str) {
        self.wait_until_waiting(instruction).await;
        let sender = self
            .waiting
            .lock()
            .expect("waiting")
            .remove(instruction)
            .expect("sender removed after it became visible");
        let _ = sender.send(());
    }
}

struct HeldPlan {
    started: Arc<Mutex<Vec<String>>>,
    waiting: Arc<Mutex<std::collections::HashMap<String, tokio::sync::oneshot::Sender<()>>>>,
    write: Option<String>,
}

impl ChildPlan for HeldPlan {
    fn identity(&self) -> Option<pet_harness::tasks::ChildIdentity> {
        Some(pet_harness::tasks::ChildIdentity {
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
        Box::pin(async move {
            let (tx, rx) = tokio::sync::oneshot::channel();
            self.started
                .lock()
                .expect("started")
                .push(ctx.instruction.clone());
            self.waiting
                .lock()
                .expect("waiting")
                .insert(ctx.instruction.clone(), tx);
            let released = tokio::select! {
                biased;
                _ = cancel.cancelled() => false,
                value = rx => value.is_ok(),
            };
            if !released {
                return ChildRunOutcome {
                    kind: ResultKind::Cancelled,
                    summary: "cancelled while it was held".to_string(),
                    changed_paths: Vec::new(),
                    artifact_refs: Vec::new(),
                    verification_state: VerificationState::Unverified,
                };
            }
            let mut changed_paths = Vec::new();
            if let (WorkspaceMode::IsolatedWrite, Some(path)) =
                (ctx.workspace_mode, self.write.as_deref())
            {
                let content = format!("written by {}\n", ctx.instruction);
                let target = ctx.workspace_root.join(path);
                if let Some(parent) = target.parent() {
                    std::fs::create_dir_all(parent).expect("child write parent");
                }
                std::fs::write(&target, &content).expect("child write");
                changed_paths.push(pet_harness::tasks::ChangedPath::added(
                    path,
                    pet_kernel::canonical::sha256_digest(content.as_bytes()),
                ));
            }
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: "child finished after it was released".to_string(),
                changed_paths,
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

impl ChildRunner for HeldRunner {
    fn pin(
        &self,
        _facts: &ChildSpawnFacts,
    ) -> Result<Option<Box<dyn ChildPlan>>, pet_harness::tasks::TaskError> {
        Ok(Some(Box::new(HeldPlan {
            started: Arc::clone(&self.started),
            waiting: Arc::clone(&self.waiting),
            write: self.write.clone(),
        })))
    }

    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async {
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: "unexpected unpinned run".to_string(),
                changed_paths: Vec::new(),
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    service: Arc<TaskService>,
    gate: Arc<HeldRunner>,
}

impl Fixture {
    fn new(label: &str, write: Option<&str>) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = open_store(&root);
        seed_connections(&store, connections_document());
        let gate = match write {
            Some(path) => HeldRunner::writing(path),
            None => Arc::new(HeldRunner {
                started: Arc::new(Mutex::new(Vec::new())),
                waiting: Arc::new(Mutex::new(std::collections::HashMap::new())),
                write: None,
            }),
        };
        let as_runner: Arc<dyn ChildRunner> = Arc::clone(&gate) as Arc<dyn ChildRunner>;
        let service = TaskService::new(TaskConfig::new(4), as_runner, root.join("tasks"))
            .with_store(store.clone());
        Fixture {
            root,
            workspace,
            store,
            service,
            gate,
        }
    }

    fn spawn_request(task: &str) -> SpawnRequest {
        SpawnRequest {
            task: task.to_string(),
            workspace_mode: WorkspaceMode::IsolatedWrite,
            allowed_paths: Vec::new(),
            budget: TaskBudget::requests(2),
            deadline_ms: None,
            role_id: None,
            detach: false,
            origin: Default::default(),
        }
    }

    fn cleanup(self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

struct SeamGuard(Option<failpoint::Seam>);

impl SeamGuard {
    fn arm(name: &str) -> SeamGuard {
        SeamGuard(Some(failpoint::arm(name)))
    }

    fn wait_hit(&self, timeout: Duration) -> bool {
        self.0.as_ref().is_some_and(|seam| seam.wait_hit(timeout))
    }

    fn release(&mut self) {
        if let Some(seam) = self.0.take() {
            seam.release();
        }
    }
}

impl Drop for SeamGuard {
    fn drop(&mut self) {
        self.release();
    }
}

fn parent_tool_registry(fixture: &Fixture) -> pet_kernel::ports::ToolRegistry {
    let bridge: Arc<dyn pet_tools::tasks::TaskControl> =
        Arc::new(pet_harness::tasks::TaskControlBridge::new(
            Arc::clone(&fixture.service),
            pet_harness::tasks::TaskWiring::default(),
        ));
    let mut tools = pet_tools::registry(&fixture.workspace);
    pet_tools::tasks::register_tools(&mut tools, bridge);
    tools
}

async fn run_parent_stop_turn(fixture: &Fixture, turn: &str) -> pet_loop::TurnReport {
    use pet_kernel::ports::PermissionMode;
    use pet_kernel::{AcceptOutcome, DedupKey};
    use pet_loop::{
        ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
        TurnControl, TurnRequest,
    };
    use pet_permission::PolicyConfig;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("answer after the child result"),
    ])));
    let identity = identity_for(turn);
    let submission = "submission:publish-window";
    fixture
        .store
        .record_turn_start(&identity, turn, Some(submission))
        .expect("turn recorded");
    fixture
        .service
        .begin_turn(turn, fixture.workspace.clone(), Some(32))
        .expect("parent ledger");
    let mut config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..LoopConfig::default()
    };
    config.child_close_idle_ms = 120;
    config.budget.max_tokens = None;
    config.budget.max_wall_clock_ms = 600_000;
    config.wall_clock_explicit = true;
    let runner = pet_loop::TurnRunner::new(
        fixture.store.clone(),
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        parent_tool_registry(fixture),
        PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&fixture.workspace), 1)
            .journal_root(&pet_kernel::paths::display_path(
                &fixture.root.join("store"),
            )),
        Arc::new(ProcessVerifier::new()),
        config,
    )
    .with_child_results(Arc::new(
        pet_harness::child_results::StoreChildResults::new(fixture.store.clone()),
    ));
    let payload = json!({"text": "deliver the child result"});
    let dedup = DedupKey::from_identity(&identity, submission);
    let receipt = match fixture
        .store
        .accept_submission(&dedup, &payload, "receipt:publish-window", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity,
        submission_id: submission.to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "deliver the child result".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    runner
        .run_turn(request, control)
        .await
        .expect("the parent turn runs")
}

fn delivery_event(fixture: &Fixture, turn: &str) -> Value {
    let identity = identity_for(turn);
    fixture
        .store
        .read_all_events(&identity.session_id, &identity.branch_id)
        .expect("events")
        .into_iter()
        .find(|event| event.category == pet_kernel::event::Category::Delivery)
        .map(|event| event.payload)
        .expect("delivery event")
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn parent_stop_after_publish_before_memory_finishes_merges_the_adopted_result() {
    let fixture = Fixture::new("publish-window", Some("adopted.txt"));
    let turn = "turn:publish-window";
    fixture
        .store
        .record_turn_start(&identity_for(turn), turn, Some("submission:publish-window"))
        .expect("turn recorded before the child settles");
    let parent = ParentScope::turn(turn, SESSION, fixture.workspace.clone(), 32);
    let receipt = fixture
        .service
        .spawn(&parent, Fixture::spawn_request("child bytes"))
        .await
        .expect("spawn");
    fixture.gate.wait_until_waiting("child bytes").await;

    let mut after_publish = SeamGuard::arm("tasks.settlement.after_store_publish");
    let mut memory = SeamGuard::arm("tasks.settlement.after_memory_update");
    fixture.gate.release("child bytes").await;
    assert!(
        after_publish.wait_hit(Duration::from_secs(10)),
        "the child's settlement published to the store before the in-memory tail"
    );

    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(
        rows[0].state, "settled",
        "the durable settlement is complete"
    );
    let visible = fixture
        .store
        .task_result_in_scope(SESSION, BRANCH, &receipt.task_id, 1)
        .expect("visible result read")
        .expect("the result is visible");
    assert_eq!(visible.summary, "child finished after it was released");
    assert!(
        fixture
            .service
            .child(&receipt.task_id)
            .is_some_and(|child| !child.phase.is_terminal()),
        "memory has not finished the settlement yet"
    );

    match fixture
        .service
        .merge_readiness(&identity_for(turn))
        .expect("merge readiness")
    {
        MergeReadiness::Ready(Some(_)) => {}
        other => panic!(
            "a durably complete settlement must be ready to merge, not skipped as pending/changed: {other:?}"
        ),
    }

    let report = run_parent_stop_turn(&fixture, turn).await;
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("adopted.txt")).expect("merged file"),
        "written by child bytes\n",
        "the parent Stop delivery merged the adopted child result instead of skipping it"
    );
    let results = fixture.store.task_results(turn).expect("results");
    assert!(
        results
            .iter()
            .any(|row| row.task_id == receipt.task_id && row.consumed_at.is_some()),
        "the merge consumed the result: {results:?}"
    );
    let delivery = delivery_event(&fixture, turn);
    let pending = delivery["pendingItems"]
        .as_array()
        .map(|items| items.iter().filter_map(Value::as_str).collect::<Vec<_>>())
        .unwrap_or_default();
    assert!(
        pending.iter().all(|item| !item.contains("not been merged")
            && !item.contains("quiescence_pending")
            && !item.contains(&receipt.task_id)),
        "nothing is reported as unmerged or pending for the child: {pending:?}"
    );

    after_publish.release();
    assert!(
        memory.wait_hit(Duration::from_secs(10)),
        "the service finishes its in-memory tail after the interleaving"
    );
    memory.release();
    assert!(fixture
        .service
        .child(&receipt.task_id)
        .is_some_and(|child| child.phase.is_terminal()));
    fixture.cleanup();
}
