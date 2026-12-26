//! `task.read` must read the durable, branch-scoped result projection, not the process-local
//! slot: detached late results outlive the parent ledger, reopen survives a restart, forks and
//! resumed revisions each answer from the caller's visible lineage, and the summary's details
//! entry actually invokes the tool.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};

use pet_harness::child_results::StoreChildResults;
use pet_harness::tasks::{
    ChildIdentity, ChildPlan, ChildRunContext, ChildRunOutcome, ChildRunner, ChildSpawnFacts,
    ParentScope, ResultKind, SpawnRequest, TaskBudget, TaskConfig, TaskControlBridge, TaskError,
    TaskService, TaskWiring, VerificationState, WorkspaceMode,
};
use pet_kernel::event::Category;
use pet_kernel::ports::{
    BoxFut, ChildResultSource, ChildTurnScope, Tool, ToolContext, ToolExecution,
};
use pet_kernel::{CancelToken, Identity};
use pet_store::branch::{BranchFork, BranchForkRequest};
use pet_store::{
    Activation, ConfigPatchRequest, NewEvent, Store, StoreOptions, TaskChildRow, TaskResultRow,
};
use pet_tools::tasks::{TaskControl, TaskRead};

const SESSION: &str = "session:task-read";
const MAIN: &str = "branch:main";
const PROFILE: &str = "profile:task-read";
const INSTANCE: &str = "instance:task-read";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-task-read-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn store_options(root: &Path) -> StoreOptions {
    StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)
}

fn open_store(root: &Path) -> Store {
    Store::open(store_options(root)).expect("store opens")
}

fn enable_detach(store: &Store) {
    store
        .config_patch(ConfigPatchRequest {
            namespace: pet_harness::config_service::CONNECTIONS_NAMESPACE.to_string(),
            expected_revision: None,
            document: json!({"fishSchool": {"enabled": true}}),
            fingerprint: json!({"fishSchool": {"enabled": true}}),
            mutation_id: "mutation:task-read-detach".to_string(),
            activation: Activation::Applied,
        })
        .expect("fish school on");
}

fn identity(branch: &str, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        branch,
    )
    .with_turn(turn)
}

fn tool_context(workspace: &Path, branch: &str, turn: &str) -> ToolContext {
    ToolContext {
        identity: identity(branch, turn).with_operation("operation:task-read"),
        workspace_root: workspace.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

struct ChildControl {
    release: tokio::sync::Semaphore,
    outcome: Mutex<Option<ChildRunOutcome>>,
    contexts: Mutex<Vec<ChildRunContext>>,
}

impl Default for ChildControl {
    fn default() -> ChildControl {
        ChildControl {
            release: tokio::sync::Semaphore::new(0),
            outcome: Mutex::new(None),
            contexts: Mutex::new(Vec::new()),
        }
    }
}

#[derive(Clone, Default)]
struct ControlledRunner {
    controls: Arc<Mutex<std::collections::HashMap<String, Arc<ChildControl>>>>,
}

struct ControlledPlan {
    runner: ControlledRunner,
}

impl ControlledRunner {
    fn control(&self, task_id: &str) -> Arc<ChildControl> {
        self.controls
            .lock()
            .expect("controls")
            .entry(task_id.to_string())
            .or_insert_with(|| Arc::new(ChildControl::default()))
            .clone()
    }

    async fn wait_started(&self, task_id: &str, count: usize) {
        let deadline = tokio::time::Instant::now() + Duration::from_secs(10);
        loop {
            if self
                .control(task_id)
                .contexts
                .lock()
                .expect("contexts")
                .len()
                >= count
            {
                return;
            }
            assert!(
                tokio::time::Instant::now() < deadline,
                "timed out waiting for run {count} of {task_id}"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }

    fn finish(&self, task_id: &str, outcome: ChildRunOutcome) {
        let control = self.control(task_id);
        *control.outcome.lock().expect("outcome") = Some(outcome);
        control.release.add_permits(1);
    }
}

async fn controlled_run(
    control: Arc<ChildControl>,
    ctx: ChildRunContext,
    cancel: CancelToken,
) -> ChildRunOutcome {
    control.contexts.lock().expect("contexts").push(ctx);
    let released = async {
        if let Ok(permit) = control.release.acquire().await {
            permit.forget();
        }
    };
    tokio::select! {
        _ = released => control
            .outcome
            .lock()
            .expect("outcome")
            .take()
            .unwrap_or_else(|| ChildRunOutcome::failed("no test outcome was set")),
        _ = cancel.cancelled() => ChildRunOutcome::cancelled("cancelled while running"),
    }
}

impl ChildRunner for ControlledRunner {
    fn run(&self, ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        let control = self.control(&ctx.task_id);
        Box::pin(controlled_run(control, ctx, cancel))
    }

    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        Ok(Some(Box::new(ControlledPlan {
            runner: self.clone(),
        })))
    }
}

impl ChildPlan for ControlledPlan {
    fn identity(&self) -> Option<ChildIdentity> {
        Some(ChildIdentity {
            provider: "test-controlled".to_string(),
            model_id: "test-controlled-model".to_string(),
            connection_id: None,
            protocol: None,
        })
    }

    fn into_run(
        self: Box<Self>,
        ctx: ChildRunContext,
        cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        let control = self.runner.control(&ctx.task_id);
        Box::pin(controlled_run(control, ctx, cancel))
    }
}

fn committed(summary: &str) -> ChildRunOutcome {
    ChildRunOutcome {
        kind: ResultKind::Committed,
        summary: summary.to_string(),
        changed_paths: Vec::new(),
        artifact_refs: Vec::new(),
        verification_state: VerificationState::Unverified,
    }
}

async fn wait_until(mut done: impl FnMut() -> bool, label: &str) {
    let deadline = tokio::time::Instant::now() + Duration::from_secs(10);
    while tokio::time::Instant::now() < deadline {
        if done() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("timed out waiting for {label}");
}

async fn read_task(
    bridge: &Arc<TaskControlBridge>,
    ctx: &ToolContext,
    arguments: Value,
) -> ToolExecution {
    let control: Arc<dyn TaskControl> = Arc::clone(bridge) as Arc<dyn TaskControl>;
    let tool = TaskRead::new(control);
    let prepared = tool.prepare(&arguments, ctx).expect("task.read prepares");
    tool.execute(&prepared, ctx.clone(), CancelToken::new())
        .await
}

fn body(execution: &ToolExecution) -> Value {
    serde_json::from_slice(execution.output.as_ref().expect("an answer"))
        .expect("task.read answer is JSON")
}

fn bridge(service: &Arc<TaskService>) -> Arc<TaskControlBridge> {
    Arc::new(TaskControlBridge::new(
        Arc::clone(service),
        TaskWiring::default(),
    ))
}

fn enable_resume_snapshot(store: &Store) {
    let document = json!({
        "assistantModelRef": {"connectionId": "conn:test", "modelId": "test-controlled-model"},
        "connections": [{
            "connectionId": "conn:test",
            "label": "test",
            "protocol": "openai_chat",
            "baseUrl": "http://127.0.0.1:1/v1",
            "models": [{
                "id": "test-controlled-model",
                "facts": {
                    "contextWindow": {"value": 131072, "source": "user"},
                    "maxOutputTokens": {"value": 8192, "source": "user"}
                }
            }]
        }]
    });
    store
        .config_patch(ConfigPatchRequest {
            namespace: pet_harness::config_service::CONNECTIONS_NAMESPACE.to_string(),
            expected_revision: None,
            document: document.clone(),
            fingerprint: document,
            mutation_id: "mutation:task-read-snapshot".to_string(),
            activation: Activation::Applied,
        })
        .expect("connections snapshot written");
}

fn seed_user(store: &Store, branch: &str, label: &str, text: &str) -> String {
    let blob = store.put_blob(text.as_bytes()).expect("blob");
    let turn = format!("turn:{label}");
    let id = identity(branch, &turn);
    let payload = json!({
        "submissionId": format!("submission:{label}"),
        "acceptanceReceiptRef": format!("receipt:{label}"),
        "intentKind": "user_message",
        "sourceKind": "ui",
        "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text": text})).expect("digest"),
        "canonicalizationVersion": "g1-cjson-v1",
        "contentRef": {
            "blobId": format!("blob:{}", blob.digest),
            "digest": blob.digest,
            "totalBytes": blob.total_bytes,
            "preview": text.chars().take(40).collect::<String>(),
            "durability": "fsynced",
            "reachable": true,
        },
    });
    let written = store
        .append_events(vec![NewEvent::new(
            format!("event:{label}-user"),
            Category::UserIntent,
            &id,
            payload,
        )])
        .expect("user event");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(SESSION, branch, last)
        .expect("publish user event");
    written[0].event_id.clone()
}

fn fork_at(
    store: &Store,
    parent_branch: &str,
    child_branch: &str,
    from_turn: &str,
    anchor: &str,
) -> String {
    let event_id = format!("event:fork-{}", child_branch.replace(':', "-"));
    let declared: BranchFork = store
        .record_branch_fork(BranchForkRequest::recall(
            &identity(parent_branch, from_turn),
            event_id,
            child_branch,
            from_turn,
            anchor,
        ))
        .expect("fork recorded");
    declared.declaration_event_id
}

fn seed_child(store: &Store, task_id: &str, branch: &str, turn: &str, origin: Option<&str>) {
    store
        .record_turn_start(&identity(branch, turn), turn, None)
        .expect("turn recorded");
    store
        .task_record_spawn(TaskChildRow {
            task_id: task_id.to_string(),
            parent_turn_id: turn.to_string(),
            parent_session_id: SESSION.to_string(),
            child_session_id: format!("session:child:{task_id}"),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 3,
            state: "running".to_string(),
            created_at: "2026-12-21T00:00:00.000Z".to_string(),
            updated_at: "2026-12-21T00:00:00.000Z".to_string(),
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
            detached: true,
            wall_clock_ms: None,
            tool_time_ms: None,
            origin: origin.map(str::to_string),
        })
        .expect("child recorded");
}

fn result_row(task_id: &str, turn: &str, revision: u64, summary: &str) -> TaskResultRow {
    TaskResultRow {
        task_id: task_id.to_string(),
        parent_turn_id: turn.to_string(),
        result_revision: revision,
        kind: "committed".to_string(),
        summary: summary.to_string(),
        result_ref: format!("task-result://{task_id}/{revision}"),
        artifact_refs: "[]".to_string(),
        verification_state: "unverified".to_string(),
        base_digest: String::new(),
        changed_paths: "[]".to_string(),
        requests_used: revision,
        recorded_at: "2026-12-21T00:01:00.000Z".to_string(),
        consumed_at: None,
        merge_committed_at: None,
        merge_claim_at: None,
    }
}

fn deliver_result(store: &Store, task_id: &str, turn: &str, revision: u64, summary: &str) {
    store
        .task_settle_run(
            task_id,
            revision,
            "settled",
            result_row(task_id, turn, revision, summary),
            "2026-12-21T00:01:00.000Z",
        )
        .expect("settlement");
}

// ---------------------------------------------------------------------------
// 1. detached late result after the parent ledger was reclaimed
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn detached_late_result_is_readable_after_the_parent_ledger_is_reclaimed() {
    let root = temp_root("late-reclaim");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    enable_detach(&store);
    let parent_identity = identity(MAIN, "turn:parent");
    store
        .record_turn_start(&parent_identity, "turn:parent", None)
        .expect("turn recorded");
    let runner = ControlledRunner::default();
    let service = TaskService::new(
        TaskConfig::new(4),
        Arc::new(runner.clone()) as Arc<dyn ChildRunner>,
        root.join("tasks"),
    )
    .with_store(store.clone());
    let parent = ParentScope::turn("turn:parent", SESSION, &workspace, 16);
    let receipt = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "late detached job".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(4),
                deadline_ms: None,
                role_id: None,
                detach: true,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawn");
    let task_id = receipt.task_id.clone();
    runner.wait_started(&task_id, 1).await;

    let ended = service.end_turn("turn:parent");
    assert!(ended.kept, "the detached child keeps the ledger: {ended:?}");
    runner.finish(&task_id, committed("late detached payload"));
    wait_until(
        || {
            store
                .task_results("turn:parent")
                .map(|rows| rows.iter().any(|row| row.task_id == task_id))
                .unwrap_or(false)
                && service.child(&task_id).is_none()
        },
        "the late settlement and the reclaimed parent ledger",
    )
    .await;
    assert!(
        service.child(&task_id).is_none(),
        "the parent ledger is really reclaimed before the read"
    );

    let read_control = bridge(&service);
    let ctx = tool_context(&workspace, MAIN, "turn:next");

    let by_id = read_task(&read_control, &ctx, json!({"taskId": task_id})).await;
    assert_eq!(
        by_id.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        by_id.summary
    );
    let view = body(&by_id);
    assert_eq!(view["status"], json!("committed"), "{view}");
    assert_eq!(view["summary"], json!("late detached payload"), "{view}");
    assert_eq!(view["resultRevision"], json!(1), "{view}");
    assert_eq!(
        view["resultRef"],
        json!(format!("task-result://{task_id}/1")),
        "{view}"
    );
    assert_eq!(view["origin"], json!("model_task_spawn"), "{view}");

    let by_revision = read_task(
        &read_control,
        &ctx,
        json!({"taskId": task_id, "revision": 1}),
    )
    .await;
    assert_eq!(
        by_revision.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        by_revision.summary
    );
    assert_eq!(
        body(&by_revision)["summary"],
        json!("late detached payload")
    );

    let by_ref = read_task(
        &read_control,
        &ctx,
        json!({"resultRef": format!("task-result://{task_id}/1")}),
    )
    .await;
    assert_eq!(
        by_ref.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        by_ref.summary
    );
    assert_eq!(body(&by_ref)["taskId"], json!(task_id));

    let wrong_revision = read_task(
        &read_control,
        &ctx,
        json!({"taskId": task_id, "revision": 99}),
    )
    .await;
    assert_ne!(
        wrong_revision.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "a missing revision must not answer with another revision: {}",
        wrong_revision.summary
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2. real store reopen and wrong scope
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn reopened_store_reads_the_durable_result_and_wrong_scope_is_refused() {
    let root = temp_root("reopen");
    let workspace = root.join("workspace");
    let task_id;
    {
        let store = open_store(&root);
        let parent_identity = identity(MAIN, "turn:parent");
        store
            .record_turn_start(&parent_identity, "turn:parent", None)
            .expect("turn recorded");
        let runner = ControlledRunner::default();
        let service = TaskService::new(
            TaskConfig::new(4),
            Arc::new(runner.clone()) as Arc<dyn ChildRunner>,
            root.join("tasks"),
        )
        .with_store(store.clone());
        let parent = ParentScope::turn("turn:parent", SESSION, &workspace, 16);
        let receipt = service
            .spawn(
                &parent,
                SpawnRequest {
                    task: "reopen job".to_string(),
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: Vec::new(),
                    budget: TaskBudget::requests(4),
                    deadline_ms: None,
                    role_id: None,
                    detach: false,
                    origin: Default::default(),
                },
            )
            .await
            .expect("spawn");
        task_id = receipt.task_id.clone();
        runner.wait_started(&task_id, 1).await;
        runner.finish(&task_id, committed("reopened durable payload"));
        wait_until(
            || {
                store
                    .task_results("turn:parent")
                    .map(|rows| rows.iter().any(|row| row.task_id == task_id))
                    .unwrap_or(false)
                    && service
                        .child(&task_id)
                        .is_some_and(|child| child.phase.is_terminal())
            },
            "the result row and terminal phase",
        )
        .await;
        wait_until(
            || Arc::strong_count(&service) == 1,
            "the child task to release the service",
        )
        .await;
        drop(service);
        drop(store);
    }

    // A fresh Store and a fresh service: no in-memory slot exists.
    let reopened = open_store(&root);
    let service = TaskService::new(
        TaskConfig::new(4),
        Arc::new(ControlledRunner::default()) as Arc<dyn ChildRunner>,
        root.join("tasks"),
    )
    .with_store(reopened);
    let read_control = bridge(&service);

    let main_ctx = tool_context(&workspace, MAIN, "turn:next");
    let ok = read_task(&read_control, &main_ctx, json!({"taskId": task_id})).await;
    assert_eq!(
        ok.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        ok.summary
    );
    assert_eq!(body(&ok)["summary"], json!("reopened durable payload"));

    let other_branch = tool_context(&workspace, "branch:other", "turn:next");
    let refused = read_task(&read_control, &other_branch, json!({"taskId": task_id})).await;
    assert_ne!(
        refused.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "another branch must not read this task: {}",
        refused.summary
    );

    let other_session = ToolContext {
        identity: Identity::new(
            PROFILE,
            INSTANCE,
            1,
            "backend:local-harness",
            "session:other",
            MAIN,
        )
        .with_turn("turn:next")
        .with_operation("operation:task-read"),
        ..main_ctx.clone()
    };
    let refused_session =
        read_task(&read_control, &other_session, json!({"taskId": task_id})).await;
    assert_ne!(
        refused_session.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "another session must not read this task: {}",
        refused_session.summary
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3. fork lineage, second fork, two resume revisions, and in-memory bypass
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fork_lineage_and_resumed_revisions_read_only_what_the_caller_can_see() {
    let root = temp_root("fork-resume");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    enable_resume_snapshot(&store);
    let parent_identity = identity(MAIN, "turn:parent");
    store
        .record_turn_start(&parent_identity, "turn:parent", None)
        .expect("turn recorded");
    let runner = ControlledRunner::default();
    let service = TaskService::new(
        TaskConfig::new(4),
        Arc::new(runner.clone()) as Arc<dyn ChildRunner>,
        root.join("tasks"),
    )
    .with_store(store.clone());
    let parent = ParentScope::turn("turn:parent", SESSION, &workspace, 16);
    let receipt = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "resume job".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(4),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawn");
    let task_id = receipt.task_id.clone();
    runner.wait_started(&task_id, 1).await;
    runner.finish(&task_id, committed("revision one"));
    wait_until(
        || {
            store
                .task_results("turn:parent")
                .map(|rows| {
                    rows.iter()
                        .any(|row| row.task_id == task_id && row.result_revision == 1)
                })
                .unwrap_or(false)
        },
        "revision one",
    )
    .await;

    let anchor_after_rev1 = seed_user(&store, MAIN, "after-rev1", "cut after revision one");
    fork_at(
        &store,
        MAIN,
        "branch:rev1",
        "turn:after-rev1",
        &anchor_after_rev1,
    );

    // Resume the child on main: revision two is written after branch:rev1's cut.
    service
        .resume_child("turn:parent", SESSION, &task_id, "second run")
        .await
        .expect("resume");
    runner.wait_started(&task_id, 2).await;
    runner.finish(&task_id, committed("revision two"));
    wait_until(
        || {
            store
                .task_results("turn:parent")
                .map(|rows| {
                    rows.iter()
                        .any(|row| row.task_id == task_id && row.result_revision == 2)
                })
                .unwrap_or(false)
        },
        "revision two",
    )
    .await;

    // A second fork from branch:rev1 inherits only what branch:rev1 could see.
    let grand_anchor = seed_user(&store, "branch:rev1", "grand", "grand anchor");
    fork_at(
        &store,
        "branch:rev1",
        "branch:grand",
        "turn:grand",
        &grand_anchor,
    );

    let read_control = bridge(&service);
    let main_ctx = tool_context(&workspace, MAIN, "turn:next");
    let latest = read_task(&read_control, &main_ctx, json!({"taskId": task_id})).await;
    assert_eq!(
        latest.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        latest.summary
    );
    assert_eq!(body(&latest)["summary"], json!("revision two"));
    assert_eq!(body(&latest)["resultRevision"], json!(2));

    let rev1 = read_task(
        &read_control,
        &main_ctx,
        json!({"taskId": task_id, "revision": 1}),
    )
    .await;
    assert_eq!(
        rev1.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        rev1.summary
    );
    assert_eq!(body(&rev1)["summary"], json!("revision one"));

    let rev2 = read_task(
        &read_control,
        &main_ctx,
        json!({"taskId": task_id, "revision": 2}),
    )
    .await;
    assert_eq!(
        rev2.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        rev2.summary
    );
    assert_eq!(body(&rev2)["summary"], json!("revision two"));

    // branch:rev1 has revision one in its visible lineage, never revision two.
    let rev1_ctx = tool_context(&workspace, "branch:rev1", "turn:next");
    let on_rev1 = read_task(&read_control, &rev1_ctx, json!({"taskId": task_id})).await;
    assert_eq!(
        on_rev1.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        on_rev1.summary
    );
    assert_eq!(body(&on_rev1)["summary"], json!("revision one"));
    assert_eq!(body(&on_rev1)["resultRevision"], json!(1));
    let post_cut = read_task(
        &read_control,
        &rev1_ctx,
        json!({"taskId": task_id, "revision": 2}),
    )
    .await;
    assert_ne!(
        post_cut.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "a post-cut revision must not leak into the fork: {}",
        post_cut.summary
    );

    let grand_ctx = tool_context(&workspace, "branch:grand", "turn:next");
    let on_grand = read_task(&read_control, &grand_ctx, json!({"taskId": task_id})).await;
    assert_eq!(
        on_grand.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        on_grand.summary
    );
    assert_eq!(body(&on_grand)["summary"], json!("revision one"));

    assert!(
        service.child(&task_id).is_some(),
        "the main child is still live in memory"
    );

    // Reopen: the same lineage answers the same revisions from durable facts.
    drop(read_control);
    wait_until(
        || Arc::strong_count(&service) == 1,
        "the resumed child task to release the service",
    )
    .await;
    drop(service);
    drop(store);
    let reopened = open_store(&root);
    let service = TaskService::new(
        TaskConfig::new(4),
        Arc::new(ControlledRunner::default()) as Arc<dyn ChildRunner>,
        root.join("tasks"),
    )
    .with_store(reopened);
    let read_control = bridge(&service);
    let main_ctx = tool_context(&workspace, MAIN, "turn:next");
    assert_eq!(
        body(&read_task(&read_control, &main_ctx, json!({"taskId": task_id})).await)["summary"],
        json!("revision two")
    );
    let rev1_ctx = tool_context(&workspace, "branch:rev1", "turn:next");
    assert_eq!(
        body(&read_task(&read_control, &rev1_ctx, json!({"taskId": task_id})).await)["summary"],
        json!("revision one")
    );
    let early_ctx = tool_context(&workspace, "branch:early", "turn:next");
    let bypass = read_task(&read_control, &early_ctx, json!({"taskId": task_id})).await;
    assert_ne!(bypass.outcome, pet_kernel::event::Outcome::Succeeded);

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3b. a fork created before spawn cannot bypass into main's in-memory child
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fork_cut_before_spawn_cannot_read_main_task_by_id() {
    let root = temp_root("fork-bypass");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    seed_user(&store, MAIN, "pre", "first main event");
    let anchor_before = seed_user(&store, MAIN, "before", "before any child");
    fork_at(&store, MAIN, "branch:early", "turn:before", &anchor_before);

    let parent_identity = identity(MAIN, "turn:parent");
    store
        .record_turn_start(&parent_identity, "turn:parent", None)
        .expect("turn recorded");
    let runner = ControlledRunner::default();
    let service = TaskService::new(
        TaskConfig::new(4),
        Arc::new(runner.clone()) as Arc<dyn ChildRunner>,
        root.join("tasks"),
    )
    .with_store(store.clone());
    let parent = ParentScope::turn("turn:parent", SESSION, &workspace, 16);
    let receipt = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "main-only job".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(4),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawn");
    let task_id = receipt.task_id.clone();
    runner.wait_started(&task_id, 1).await;
    runner.finish(&task_id, committed("main-only payload"));
    wait_until(
        || {
            store
                .task_results("turn:parent")
                .map(|rows| rows.iter().any(|row| row.task_id == task_id))
                .unwrap_or(false)
        },
        "main result",
    )
    .await;
    assert!(
        service.child(&task_id).is_some(),
        "the main child is live in memory while branch:early probes"
    );

    let read_control = bridge(&service);
    let main_ctx = tool_context(&workspace, MAIN, "turn:next");
    let ok = read_task(&read_control, &main_ctx, json!({"taskId": task_id})).await;
    assert_eq!(
        ok.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        ok.summary
    );

    let early_ctx = tool_context(&workspace, "branch:early", "turn:next");
    let bypass = read_task(&read_control, &early_ctx, json!({"taskId": task_id})).await;
    assert_ne!(
        bypass.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "a sibling fork must not read main's task by id: {}",
        bypass.summary
    );
    let wrong_branch = tool_context(&workspace, "branch:other", "turn:next");
    let bypass_other = read_task(&read_control, &wrong_branch, json!({"taskId": task_id})).await;
    assert_ne!(bypass_other.outcome, pet_kernel::event::Outcome::Succeeded);

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 4. summary truthfulness and directly usable details entry
// ---------------------------------------------------------------------------

fn scope(branch: &str, turn: &str) -> ChildTurnScope {
    ChildTurnScope {
        session_id: SESSION.to_string(),
        branch_id: branch.to_string(),
        turn_id: turn.to_string(),
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn summary_lines_name_source_run_inheritance_merge_state_and_usable_details() {
    let root = temp_root("summary");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    seed_user(&store, MAIN, "t1", "turn one");
    seed_child(
        &store,
        "task:cross",
        MAIN,
        "turn:t1",
        Some("model_task_spawn"),
    );
    deliver_result(&store, "task:cross", "turn:t1", 1, "cross turn payload");
    let anchor = seed_user(&store, MAIN, "t2", "cut after result");
    fork_at(&store, MAIN, "branch:fork", "turn:t2", &anchor);
    // A claim without a committed merge is not a merge.
    store
        .task_mark_consumed("task:cross", 1, "2026-12-21T00:02:00.000Z")
        .expect("claim");

    // Automatic reviewer is excluded; a model reviewer is an ordinary child.
    seed_child(&store, "task:auto", MAIN, "turn:t1", Some("auto_reviewer"));
    deliver_result(&store, "task:auto", "turn:t1", 1, "auto reviewer payload");
    seed_child(
        &store,
        "task:model-review",
        MAIN,
        "turn:t1",
        Some("model_task_spawn"),
    );
    deliver_result(
        &store,
        "task:model-review",
        "turn:t1",
        1,
        "model reviewer payload",
    );

    let source = StoreChildResults::new(store.clone());
    let adoption = source
        .adopted_for_turn(&scope(MAIN, "turn:next"))
        .expect("cross-turn results are offered");
    assert!(
        !adoption.text.contains("auto reviewer payload"),
        "automatic reviewer stays excluded: {}",
        adoption.text
    );
    assert!(
        adoption.text.contains("model reviewer payload"),
        "ordinary model reviewer still travels: {}",
        adoption.text
    );
    assert!(
        adoption.text.contains("cross turn payload"),
        "cross-turn result travels: {}",
        adoption.text
    );
    assert!(
        adoption.text.contains("earlier turn turn:t1") || adoption.text.contains("turn:t1"),
        "source turn is named: {}",
        adoption.text
    );
    assert!(
        adoption.text.contains("merged into the workspace: no"),
        "a claim without a committed merge must not say merged: {}",
        adoption.text
    );
    assert!(
        adoption
            .text
            .contains("{\"taskId\":\"task:cross\",\"revision\":1}"),
        "details entry names the exact arguments: {}",
        adoption.text
    );
    assert!(
        adoption.text.contains("task-result://task:cross/1"),
        "resultRef stays in the summary: {}",
        adoption.text
    );

    // Fork branch sees the inherited result and says so.
    let fork_source = StoreChildResults::new(store.clone());
    let fork_adoption = fork_source
        .adopted_for_turn(&scope("branch:fork", "turn:next"))
        .expect("inherited result offered in fork");
    assert!(
        fork_adoption.text.contains("inherited from branch")
            && fork_adoption.text.contains("branch:main"),
        "inherited source is named: {}",
        fork_adoption.text
    );

    // The details argument works verbatim through the real task.read tool.
    let runner = ControlledRunner::default();
    let service = TaskService::new(
        TaskConfig::new(4),
        Arc::new(runner.clone()) as Arc<dyn ChildRunner>,
        root.join("tasks"),
    )
    .with_store(store.clone());
    let read_control = bridge(&service);
    let ctx = tool_context(&workspace, MAIN, "turn:next");
    let details = read_task(
        &read_control,
        &ctx,
        json!({"taskId": "task:cross", "revision": 1}),
    )
    .await;
    assert_eq!(
        details.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        details.summary
    );
    assert_eq!(body(&details)["summary"], json!("cross turn payload"));

    let by_ref = read_task(
        &read_control,
        &ctx,
        json!({"resultRef": "task-result://task:cross/1"}),
    )
    .await;
    assert_eq!(
        by_ref.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        by_ref.summary
    );

    // A committed merge is reported as yes.
    let root2 = temp_root("summary-merged");
    let store2 = open_store(&root2);
    seed_user(&store2, MAIN, "m1", "merged turn");
    seed_child(
        &store2,
        "task:merged",
        MAIN,
        "turn:m1",
        Some("model_task_spawn"),
    );
    deliver_result(&store2, "task:merged", "turn:m1", 1, "merged payload");
    let entry = pet_store::tasks::MergeEntry::new("task:merged".to_string(), 1);
    store2
        .claim_merge_results(std::slice::from_ref(&entry), "2026-12-21T00:02:00.000Z")
        .expect("claim batch");
    store2
        .commit_merge_results(&[entry], "2026-12-21T00:03:00.000Z")
        .expect("commit merge");
    let merged_adoption = StoreChildResults::new(store2)
        .adopted_for_turn(&scope(MAIN, "turn:next"))
        .expect("merged result offered");
    assert!(
        merged_adoption
            .text
            .contains("merged into the workspace: yes"),
        "a committed merge is reported as yes: {}",
        merged_adoption.text
    );

    let _ = std::fs::remove_dir_all(&root);
    let _ = std::fs::remove_dir_all(&root2);
}
