//! task.read / wait / adoption follow the visible branch lineage, before and after clear.
//!
//! A result whose lane event is visible in the caller's lineage is readable with its full
//! detail — including an ancestor result inherited across a fork, where the index row's parent
//! turn belongs to the parent branch. Once a clear boundary or retention hides the event, the
//! already-eventized result must not reappear through the legacy `task_results` SQL fallback;
//! only a genuinely un-eventized legacy row keeps that fallback.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::child_results::StoreChildResults;
use pet_harness::tasks::{ChildRunContext, ChildRunOutcome, ChildRunner, TaskConfig, TaskService};
use pet_kernel::event::Category;
use pet_kernel::ports::{BoxFut, ChildResultSource, ChildTurnScope, Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::branch::BranchForkRequest;
use pet_store::{NewEvent, Store, StoreOptions, TaskResultRow};
use pet_tools::background::BackgroundProcesses;
use pet_tools::tasks::TaskReadRequest;
use pet_tools::wait::WaitTool;

const SESSION: &str = "session:visibility";
const MAIN: &str = "branch:main";
const FORK: &str = "branch:fork";
const TURN: &str = "turn:parent";

struct NeverRunner;

impl ChildRunner for NeverRunner {
    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async { ChildRunOutcome::failed("this fixture spawns no child") })
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-task-visibility-{label}-{}-{}",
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
        "profile:vis",
        "instance:vis",
        1,
    ))
    .expect("store opens")
}

fn identity(branch: &str, turn: &str) -> Identity {
    Identity::new(
        "profile:vis",
        "instance:vis",
        1,
        "backend:local-harness",
        SESSION,
        branch,
    )
    .with_turn(turn)
}

fn tool_context(branch: &str, turn: &str) -> ToolContext {
    ToolContext {
        identity: identity(branch, turn).with_operation("operation:visibility"),
        workspace_root: PathBuf::from("."),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn scope(branch: &str) -> ChildTurnScope {
    ChildTurnScope {
        session_id: SESSION.to_string(),
        branch_id: branch.to_string(),
        turn_id: "turn:next".to_string(),
    }
}

fn seed_user(store: &Store, branch: &str, event_id: &str, text: &str) -> String {
    let identity = identity(branch, TURN);
    let written = store
        .append_events(vec![NewEvent::new(
            event_id,
            Category::UserIntent,
            &identity,
            json!({
                "submissionId": format!("submission:{event_id}"),
                "acceptanceReceiptRef": format!("receipt:{event_id}"),
                "intentKind": "user_message",
                "sourceKind": "ui",
                "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text": text}))
                    .expect("digest"),
                "canonicalizationVersion": "g1-cjson-v1",
            }),
        )])
        .expect("user event");
    let high = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(SESSION, branch, high)
        .expect("publish user event");
    written[0].event_id.clone()
}

fn result_row(task_id: &str) -> TaskResultRow {
    TaskResultRow {
        task_id: task_id.to_string(),
        parent_turn_id: TURN.to_string(),
        result_revision: 1,
        kind: "committed".to_string(),
        summary: "VISIBLE-RESULT".to_string(),
        result_ref: format!("task-result://{task_id}/1"),
        artifact_refs: "[]".to_string(),
        verification_state: "unverified".to_string(),
        base_digest: String::new(),
        changed_paths: "[]".to_string(),
        requests_used: 1,
        recorded_at: "2026-12-21T00:01:00.000Z".to_string(),
        consumed_at: None,
        merge_committed_at: None,
        merge_claim_at: None,
    }
}

fn service_for(store: &Store, root: &Path) -> Arc<TaskService> {
    TaskService::new(
        TaskConfig::new(1),
        Arc::new(NeverRunner),
        root.join("tasks"),
    )
    .with_store(store.clone())
}

async fn wait_for(store: &Store, service: &Arc<TaskService>, branch: &str) -> (Value, String) {
    let background = Arc::new(BackgroundProcesses::new());
    let inputs = Arc::new(AsyncInputs::new(
        store.clone(),
        Arc::clone(service),
        background,
    ));
    let tool = WaitTool::new(inputs.async_inputs());
    let ctx = tool_context(branch, "turn:next");
    let arguments = json!({"taskId": "task:vis", "timeoutMs": 50});
    let prepared = tool.prepare(&arguments, &ctx).expect("wait prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    let details = execution.details.clone().unwrap_or(Value::Null);
    let output = execution
        .output
        .as_deref()
        .map(String::from_utf8_lossy)
        .map(|text| text.to_string())
        .unwrap_or_default();
    (details, output)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn clear_hides_eventized_results_from_read_wait_and_adoption_and_fork_inherits_detail() {
    let root = temp_root("clear");
    let store = open(&root);
    let main_id = identity(MAIN, TURN);
    store
        .record_turn_start(&main_id, TURN, None)
        .expect("turn recorded");
    seed_user(&store, MAIN, "event:user-before", "before the result");
    store
        .task_record_result(result_row("task:vis"))
        .expect("result recorded");
    let anchor = seed_user(&store, MAIN, "event:anchor-after", "cut after the result");
    store
        .record_branch_fork(BranchForkRequest::recall(
            &main_id,
            "event:fork-visibility",
            FORK,
            TURN,
            &anchor,
        ))
        .expect("fork recorded");
    let service = service_for(&store, &root);
    let results = StoreChildResults::new(store.clone());

    // Before clear: read, adoption, wait all see the result on main and through the fork.
    for branch in [MAIN, FORK] {
        let view = service
            .read_in_scope(
                &TaskReadRequest {
                    task_id: "task:vis".to_string(),
                    revision: Some(1),
                    result_ref: None,
                },
                &identity(branch, "turn:next"),
            )
            .unwrap_or_else(|error| panic!("{branch} task.read before clear: {error}"));
        assert_eq!(view["summary"], json!("VISIBLE-RESULT"), "{branch}: {view}");
        let adoption = results
            .adopted_for_turn(&scope(branch))
            .unwrap_or_else(|| panic!("{branch} adoption before clear"));
        assert!(
            adoption.text.contains("VISIBLE-RESULT"),
            "{branch}: {}",
            adoption.text
        );
        assert_eq!(adoption.refs, vec!["task:vis@1".to_string()]);
        let (details, output) = wait_for(&store, &service, branch).await;
        assert_eq!(
            details["reason"],
            json!("result"),
            "{branch} wait before clear: {details:?} / {output}"
        );
        assert_eq!(
            details["summary"],
            json!("VISIBLE-RESULT"),
            "{branch}: {details:?}"
        );
        assert_eq!(
            details["references"],
            json!(["task-result://task:vis/1"]),
            "{branch}: {details:?}"
        );
        assert!(
            !output.contains("receipt: already delivered"),
            "{branch}: the unaccepted result still carries a receipt: {output}"
        );
    }
    // Exact reads resolve an inherited ancestor result even though its index row belongs to the
    // parent branch.
    for branch in [MAIN, FORK] {
        let exact = store
            .task_result_in_scope(SESSION, branch, "task:vis", 1)
            .expect("exact read")
            .unwrap_or_else(|| panic!("{branch} exact read before clear"));
        assert_eq!(exact.summary, "VISIBLE-RESULT");
        let latest = store
            .task_latest_result_in_scope(SESSION, branch, "task:vis")
            .expect("latest read")
            .unwrap_or_else(|| panic!("{branch} latest read before clear"));
        assert_eq!(latest.result_revision, 1);
    }

    // Clear the session history: the eventized result is hidden on every branch.
    store
        .invalidate_history_memory(&main_id, "clear")
        .expect("clear boundary");
    for branch in [MAIN, FORK] {
        assert!(
            store
                .task_results_unaccepted_in_scope(SESSION, branch)
                .expect("unaccepted")
                .is_empty(),
            "{branch}: a cleared eventized result must not resurrect as unaccepted"
        );
        assert!(
            store
                .task_results_in_scope(SESSION, branch)
                .expect("results")
                .is_empty(),
            "{branch}: a cleared eventized result must not resurrect through legacy SQL"
        );
        assert!(store
            .task_result_in_scope(SESSION, branch, "task:vis", 1)
            .expect("exact")
            .is_none());
        assert!(store
            .task_latest_result_in_scope(SESSION, branch, "task:vis")
            .expect("latest")
            .is_none());
        let read = service.read_in_scope(
            &TaskReadRequest {
                task_id: "task:vis".to_string(),
                revision: Some(1),
                result_ref: None,
            },
            &identity(branch, "turn:next"),
        );
        assert!(
            read.is_err(),
            "{branch}: task.read after clear must not see the result: {read:?}"
        );
        let adoption = results.adopted_for_turn(&scope(branch));
        assert!(
            adoption.is_none(),
            "{branch}: adoption after clear: {adoption:?}"
        );
        let (details, output) = wait_for(&store, &service, branch).await;
        assert_ne!(
            details["reason"],
            json!("result"),
            "{branch}: wait after clear must not return the cleared result: {details:?} / {output}"
        );
        assert!(
            !output.contains("VISIBLE-RESULT"),
            "{branch}: wait output resurrects the cleared summary: {output}"
        );
    }
    drop(results);
    drop(service);
    drop(store);
    let reopened = open(&root);
    let service = service_for(&reopened, &root);
    let results = StoreChildResults::new(reopened.clone());
    for branch in [MAIN, FORK] {
        assert!(reopened
            .task_results_unaccepted_in_scope(SESSION, branch)
            .expect("unaccepted")
            .is_empty());
        assert!(service
            .read_in_scope(
                &TaskReadRequest {
                    task_id: "task:vis".to_string(),
                    revision: Some(1),
                    result_ref: None,
                },
                &identity(branch, "turn:next"),
            )
            .is_err());
        assert!(results.adopted_for_turn(&scope(branch)).is_none());
    }
    let _ = std::fs::remove_dir_all(&root);
}
