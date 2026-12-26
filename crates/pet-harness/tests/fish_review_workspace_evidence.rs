//! P1-4: incomplete workspace scans must not be read as "nothing changed".
//!
//! These tests use real fixtures and the real tool path: a real 17 MiB file created by a
//! failing `exec.run`, a real 4096-file wall for a truncated scan, a real `task.merge`
//! writing beyond that wall, and a complete unchanged verification command that must not
//! manufacture another review.

use std::collections::VecDeque;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, Weak};
use std::time::{Duration, Instant};

use pet_harness::config_service::ConfigService;
use pet_harness::tasks::{ParentScope, SpawnRequest, TaskBudget, TaskOrigin, WorkspaceMode};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::{FinishReason, TerminalState};
use pet_kernel::ports::{
    BoxFut, CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
    ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::CancelToken;
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use serde_json::json;

const FINDING: &str = "review-marker: workspace evidence gap";
const BIG_BYTES: usize = 17 * 1024 * 1024;

fn temp_root(label: &str) -> std::path::PathBuf {
    let root = std::env::temp_dir().join(format!(
        "fish-review-evidence-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn exec_script_call(
    workspace: &Path,
    label: &str,
    windows_body: &str,
    unix_body: &str,
) -> ScriptedToolCall {
    if cfg!(windows) {
        let path = workspace.join(format!("{label}.cmd"));
        std::fs::write(&path, windows_body.replace('\n', "\r\n")).expect("helper script");
        ScriptedToolCall {
            name: "exec.run".into(),
            arguments: json!({
                "program": "cmd",
                "args": ["/c", pet_kernel::paths::native_path(&display(&path))],
            }),
            delay_ms: None,
        }
    } else {
        let path = workspace.join(format!("{label}.sh"));
        std::fs::write(&path, unix_body).expect("helper script");
        ScriptedToolCall {
            name: "exec.run".into(),
            arguments: json!({
                "program": "sh",
                "args": [pet_kernel::paths::native_path(&display(&path))],
            }),
            delay_ms: None,
        }
    }
}

fn open_harness(
    label: &str,
    workspace: &Path,
    provider: Arc<dyn Provider>,
    interactive: bool,
) -> Arc<Harness> {
    let root = workspace.parent().expect("workspace root");
    let mut config = HarnessConfig::new(root.join("store"), workspace);
    config.task_children = 3;
    config.loop_config.turn_checkpoints = false;
    config.loop_config.budget.max_model_requests = Some(32);
    let harness = Arc::new(if interactive {
        config.workflow = ApprovalPolicy::Allow;
        config.loop_config.mode = PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        Harness::open(config).unwrap().with_provider(provider)
    } else {
        Harness::open(config)
            .unwrap()
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider)
    });
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":label}),
            mutation_id: "mutation:school".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();
    harness
}

fn seed_model_delegation_row(store: &pet_store::Store, turn_id: &str) {
    let now = "2026-12-25T00:00:00.000Z".to_string();
    let task_id = format!("task:fixture-delegation:{turn_id}");
    store
        .task_record_spawn(pet_store::TaskChildRow {
            task_id: task_id.clone(),
            parent_turn_id: turn_id.to_string(),
            parent_session_id: String::new(),
            child_session_id: format!("session:{task_id}"),
            workspace_mode: "read_only".into(),
            allowed_paths: Vec::new(),
            reserved_requests: 2,
            state: "settled".into(),
            created_at: now.clone(),
            updated_at: now,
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
            detached: false,
            wall_clock_ms: None,
            tool_time_ms: None,
            origin: Some("model_task_spawn".into()),
        })
        .expect("record fixture model delegation");
}

async fn run_turn_payload(
    harness: &Arc<Harness>,
    turn: &str,
    payload: serde_json::Value,
) -> pet_loop::TurnReport {
    seed_model_delegation_row(harness.store(), turn);
    let submission = format!("submission:{}", turn.replace(':', "-"));
    harness
        .run_once(
            harness.instance_identity().with_turn(turn),
            &submission,
            &payload,
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        )
        .await
        .expect("turn runs")
}

async fn run_turn_once(harness: &Arc<Harness>, turn: &str) -> pet_loop::TurnReport {
    run_turn_payload(harness, turn, json!({"text":"produce the deliverable"})).await
}

fn payload_declaring_artifact(workspace: &Path, artifact: &Path) -> serde_json::Value {
    let command = if cfg!(windows) {
        json!(["cmd", "/c", "exit", "0"])
    } else {
        json!(["sh", "-c", "true"])
    };
    json!({
        "text": "produce the deliverable",
        "verification": {
            "mode": "command",
            "command": command,
            "cwd": display(workspace),
            "expectExitCode": 0,
            "expectFile": display(artifact),
        }
    })
}

fn review_requests(requests: &[ProviderRequest]) -> usize {
    requests
        .iter()
        .filter(|request| {
            request
                .messages
                .iter()
                .any(|message| message.text.contains("独立挑刺"))
        })
        .count()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_failing_exec_that_creates_a_17mib_file_is_not_an_unchanged_workspace() {
    let root = temp_root("17mib");
    let workspace = root.join("workspace");
    let target = workspace.join("big-output.bin");
    let target_native = pet_kernel::paths::native_path(&display(&target));
    let call = exec_script_call(
        &workspace,
        "make-big",
        &format!(
            "@echo off\npowershell -NoProfile -Command \"[System.IO.File]::WriteAllBytes('{}', (New-Object byte[] {}))\"\nexit /b 1\n",
            target_native, BIG_BYTES
        ),
        &format!(
            "head -c {} /dev/zero > '{}'\nexit 1\n",
            BIG_BYTES,
            target_native
        ),
    );
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![call]),
        ScriptedTurn::text("draft"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::text("revised"),
        ScriptedTurn::text("unexpected-extra-review"),
        ScriptedTurn::text("unexpected-final"),
    ])));
    let harness = open_harness("17mib", &workspace, provider.clone(), true);
    let report = tokio::time::timeout(
        Duration::from_secs(60),
        run_turn_once(&harness, "turn:17mib"),
    )
    .await
    .expect("turn finishes");
    assert_eq!(
        review_requests(&provider.requests()),
        1,
        "the oversized new file leaves the scan unable to prove no change; review must run: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "revised", "{:?}", report.reason_codes);
    let bytes = std::fs::read(&target).expect("17 MiB file exists");
    assert_eq!(bytes.len(), BIG_BYTES);
    assert!(
        bytes.iter().all(|byte| *byte == 0),
        "fixture writes zero bytes"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_truncated_scan_past_4096_files_still_triggers_the_review() {
    let root = temp_root("truncated");
    let workspace = root.join("workspace");
    let target = workspace.join("zzz-result.txt");
    let call = exec_script_call(
        &workspace,
        "run",
        "echo truncated-target> zzz-result.txt\n",
        "echo truncated-target > zzz-result.txt\n",
    );
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![call]),
        ScriptedTurn::text("draft"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::text("revised"),
        ScriptedTurn::text("unexpected-extra-review"),
        ScriptedTurn::text("unexpected-final"),
    ])));
    let harness = open_harness("truncated", &workspace, provider.clone(), true);
    // Seed the wall after the helper exists, so the run itself creates the file beyond
    // the scan boundary.
    for index in 0..4_096 {
        std::fs::write(workspace.join(format!("a{index:04}.txt")), b"x").expect("seed file");
    }
    let report = tokio::time::timeout(
        Duration::from_secs(90),
        run_turn_once(&harness, "turn:truncated"),
    )
    .await
    .expect("turn finishes");
    assert_eq!(
        review_requests(&provider.requests()),
        1,
        "a truncated scan with an empty change list cannot keep the old candidate: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "revised", "{:?}", report.reason_codes);
    let content = std::fs::read_to_string(&target).expect("target exists");
    assert_eq!(content.trim(), "truncated-target");
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_complete_unchanged_verification_command_does_not_trigger_another_review() {
    let root = temp_root("verify");
    let workspace = root.join("workspace");
    let note = workspace.join("note.txt");
    let call = exec_script_call(
        &workspace,
        "verify",
        "echo verification-ok\n",
        "echo verification-ok\n",
    );
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({"path": display(&note), "content": "first"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("draft"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::tool_use(vec![call]),
        ScriptedTurn::text("final"),
        ScriptedTurn::text("unexpected-extra-review"),
        ScriptedTurn::text("unexpected-final"),
    ])));
    let harness = open_harness("verify", &workspace, provider.clone(), true);
    let report = tokio::time::timeout(
        Duration::from_secs(60),
        run_turn_once(&harness, "turn:verify"),
    )
    .await
    .expect("turn finishes");
    assert!(
        provider.requests().iter().any(|request| request
            .messages
            .iter()
            .any(|message| message.text.contains("verification-ok"))),
        "the verification command really ran and its output returned to the model"
    );
    assert_eq!(
        review_requests(&provider.requests()),
        1,
        "a complete scan proving no change must not restart the review loop: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
    assert_eq!(std::fs::read_to_string(&note).expect("note"), "first");
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// P1-3 follow-up: doc.replace committed paths and tracked-path capacity.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn exec_modifying_a_doc_replace_target_in_a_skipped_directory_triggers_review_again() {
    let root = temp_root("doc-replace-reworked");
    let workspace = root.join("workspace");
    let target = workspace.join("target").join("report.docx");
    std::fs::create_dir_all(target.parent().expect("target parent")).expect("target dir");
    let fixture =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures/report.docx");
    std::fs::copy(&fixture, &target).expect("copy docx fixture");
    let call = exec_script_call(
        &workspace,
        "overwrite-docx",
        "echo exec-modified> target\\report.docx\n",
        "echo exec-modified > target/report.docx\n",
    );
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "doc.read".into(),
            arguments: json!({"path": display(&target)}),
            delay_ms: None,
        }]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "doc.replace".into(),
            arguments: json!({
                "path": display(&target),
                "oldText": "待补完的实验数据",
                "newText": "已完成的三组数据",
            }),
            delay_ms: None,
        }]),
        ScriptedTurn::text("draft"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::tool_use(vec![call]),
        ScriptedTurn::text("revised"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::text("final"),
        ScriptedTurn::text("unexpected-extra-review"),
        ScriptedTurn::text("unexpected-final"),
    ])));
    let harness = open_harness("doc-replace-reworked", &workspace, provider.clone(), true);
    let report = tokio::time::timeout(
        Duration::from_secs(60),
        run_turn_once(&harness, "turn:doc-replace-reworked"),
    )
    .await
    .expect("turn finishes");
    assert_eq!(
        std::fs::read_to_string(&target).expect("target").trim(),
        "exec-modified"
    );
    assert_eq!(
        review_requests(&provider.requests()),
        2,
        "doc.replace committed a direct target path; an exec rework of the same skipped file must invalidate the first review: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_new_skipped_deliverable_path_is_tracked_after_sixty_four_other_paths() {
    let root = temp_root("tracked-capacity");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(workspace.join("target")).expect("target dir");
    let target = workspace.join("target").join("report.txt");
    let fill_call = exec_script_call(
        &workspace,
        "fill-sixty-four",
        "@echo off\nfor /L %%i in (1,1,64) do echo x> gen-%%i.txt\n",
        "for i in $(seq 1 64); do echo x > gen-$i.txt; done\n",
    );
    let modify_call = exec_script_call(
        &workspace,
        "modify-after-fill",
        "echo v2> target\\report.txt\n",
        "echo v2 > target/report.txt\n",
    );
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![fill_call]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({"path": display(&target), "content": "v1"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("draft"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::tool_use(vec![modify_call]),
        ScriptedTurn::text("revised"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::text("final"),
        ScriptedTurn::text("unexpected-extra-review"),
        ScriptedTurn::text("unexpected-final"),
    ])));
    let harness = open_harness("tracked-capacity", &workspace, provider.clone(), true);
    let report = tokio::time::timeout(
        Duration::from_secs(90),
        run_turn_once(&harness, "turn:tracked-capacity"),
    )
    .await
    .expect("turn finishes");
    assert_eq!(
        std::fs::read_to_string(&target).expect("target").trim(),
        "v2"
    );
    assert_eq!(
        review_requests(&provider.requests()),
        2,
        "a new deliverable path past the 64-path tracking ceiling must stay fingerprinted instead of being dropped: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// P1-3: deliverable changes inside scan-skipped directories.
// ---------------------------------------------------------------------------

fn seed_skipped_artifact(workspace: &Path, content: &str) -> std::path::PathBuf {
    let target = workspace.join("target").join("report.txt");
    std::fs::create_dir_all(target.parent().expect("target parent")).expect("target dir");
    std::fs::write(&target, content).expect("seed deliverable");
    target
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_exec_that_changes_a_declared_deliverable_in_a_skipped_directory_triggers_review() {
    let root = temp_root("skipped-success");
    let workspace = root.join("workspace");
    let target = seed_skipped_artifact(&workspace, "before");
    let call = exec_script_call(
        &workspace,
        "change-target",
        "echo after> target\\report.txt\n",
        "echo after > target/report.txt\n",
    );
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![call]),
        ScriptedTurn::text("draft"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::text("revised"),
        ScriptedTurn::text("unexpected-extra-review"),
        ScriptedTurn::text("unexpected-final"),
    ])));
    let harness = open_harness("skipped-success", &workspace, provider.clone(), true);
    let report = tokio::time::timeout(
        Duration::from_secs(60),
        run_turn_payload(
            &harness,
            "turn:skipped-success",
            payload_declaring_artifact(&workspace, &target),
        ),
    )
    .await
    .expect("turn finishes");
    assert_eq!(
        review_requests(&provider.requests()),
        1,
        "the declared deliverable changed inside a skipped scan directory: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "revised", "{:?}", report.reason_codes);
    assert_eq!(
        std::fs::read_to_string(&target).expect("target").trim(),
        "after"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_failing_exec_that_wrote_a_skipped_deliverable_still_triggers_review() {
    let root = temp_root("skipped-failed");
    let workspace = root.join("workspace");
    let target = seed_skipped_artifact(&workspace, "before");
    let call = exec_script_call(
        &workspace,
        "change-target-fail",
        "echo after> target\\report.txt\nexit /b 1\n",
        "echo after > target/report.txt\nexit 1\n",
    );
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![call]),
        ScriptedTurn::text("draft"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::text("revised"),
        ScriptedTurn::text("unexpected-extra-review"),
        ScriptedTurn::text("unexpected-final"),
    ])));
    let harness = open_harness("skipped-failed", &workspace, provider.clone(), true);
    let report = tokio::time::timeout(
        Duration::from_secs(60),
        run_turn_payload(
            &harness,
            "turn:skipped-failed",
            payload_declaring_artifact(&workspace, &target),
        ),
    )
    .await
    .expect("turn finishes");
    assert_eq!(
        review_requests(&provider.requests()),
        1,
        "a failed exec still changed the skipped deliverable on disk: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "revised", "{:?}", report.reason_codes);
    assert_eq!(
        std::fs::read_to_string(&target).expect("target").trim(),
        "after"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn exec_modifying_a_previously_reviewed_skipped_candidate_forces_review_again() {
    let root = temp_root("skipped-reworked");
    let workspace = root.join("workspace");
    let target = seed_skipped_artifact(&workspace, "placeholder");
    let call = exec_script_call(
        &workspace,
        "rework-target",
        "echo v2> target\\report.txt\n",
        "echo v2 > target/report.txt\n",
    );
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({"path": display(&target), "content": "v1"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("draft"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::tool_use(vec![call]),
        ScriptedTurn::text("revised"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::text("final"),
        ScriptedTurn::text("unexpected-extra-review"),
        ScriptedTurn::text("unexpected-final"),
    ])));
    let harness = open_harness("skipped-reworked", &workspace, provider.clone(), true);
    let report = tokio::time::timeout(
        Duration::from_secs(60),
        run_turn_once(&harness, "turn:skipped-reworked"),
    )
    .await
    .expect("turn finishes");
    assert_eq!(
        std::fs::read_to_string(&target).expect("target").trim(),
        "v2"
    );
    assert_eq!(
        review_requests(&provider.requests()),
        2,
        "reworking a reviewed skipped candidate must not reuse the old review: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_unchanged_verification_command_with_a_skipped_deliverable_does_not_review() {
    let root = temp_root("skipped-control");
    let workspace = root.join("workspace");
    let target = seed_skipped_artifact(&workspace, "stable");
    std::fs::create_dir_all(workspace.join("node_modules")).expect("node_modules");
    std::fs::write(
        workspace.join("node_modules").join("dep.js"),
        "module
",
    )
    .expect("dependency");
    let call = exec_script_call(
        &workspace,
        "verify-only",
        "echo verification-ok
",
        "echo verification-ok
",
    );
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![call]),
        ScriptedTurn::text("final"),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::text("unexpected-after-review"),
    ])));
    let harness = open_harness("skipped-control", &workspace, provider.clone(), true);
    let report = tokio::time::timeout(
        Duration::from_secs(60),
        run_turn_payload(
            &harness,
            "turn:skipped-control",
            payload_declaring_artifact(&workspace, &target),
        ),
    )
    .await
    .expect("turn finishes");
    assert!(
        provider.requests().iter().any(|request| request
            .messages
            .iter()
            .any(|message| message.text.contains("verification-ok"))),
        "the verification command really ran"
    );
    assert_eq!(
        review_requests(&provider.requests()),
        0,
        "an unchanged tracked deliverable with ordinary skipped dependency directories must not          trigger a review on every verification: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
    assert_eq!(
        std::fs::read_to_string(&target).expect("target").trim(),
        "stable"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// A real task.merge whose committed path lands beyond a truncated scan.
// ---------------------------------------------------------------------------

struct MergeRoute {
    harness: Mutex<Option<Weak<Harness>>>,
    workspace: std::path::PathBuf,
    parent_turn: String,
    session: String,
    child_spawned: AtomicBool,
    child_requests: AtomicUsize,
    parent_turns: Mutex<VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
}

impl MergeRoute {
    fn new(label: &str, workspace: &Path, session: &str) -> MergeRoute {
        let text = |value: &str| ProviderOutcome {
            finish_reason: FinishReason::Stop,
            usage: Usage::reported(10, 5),
            text: value.to_string(),
            reasoning: String::new(),
            tool_calls: Vec::new(),
            attempts: 1,
        };
        MergeRoute {
            harness: Mutex::new(None),
            workspace: workspace.to_path_buf(),
            parent_turn: format!("turn:{label}"),
            session: session.to_string(),
            child_spawned: AtomicBool::new(false),
            child_requests: AtomicUsize::new(0),
            // The second "draft" answers the round that carries the settled child's
            // result notice; the first is the initial answer.
            parent_turns: Mutex::new(VecDeque::from([
                text("draft"),
                text("draft"),
                text("revised"),
                text("unexpected-extra-review"),
                text("unexpected-final"),
            ])),
            requests: Mutex::new(Vec::new()),
        }
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }

    async fn seed_child_workspace_wall(&self) {
        let harness = self
            .harness
            .lock()
            .expect("harness")
            .as_ref()
            .and_then(Weak::upgrade)
            .expect("harness handle");
        let tasks = harness.tasks();
        let bound = tasks
            .pool(&self.parent_turn)
            .expect("parent pool")
            .lock()
            .expect("pool")
            .bound();
        let scope = ParentScope {
            parent_turn_id: self.parent_turn.clone(),
            parent_session_id: self.session.clone(),
            depth: 0,
            workspace_root: self.workspace.clone(),
            parent_scope_roots: Vec::new(),
            request_bound: bound,
        };
        let receipt = tasks
            .spawn(
                &scope,
                SpawnRequest {
                    task: "write the merged target".into(),
                    workspace_mode: WorkspaceMode::IsolatedWrite,
                    allowed_paths: Vec::new(),
                    budget: TaskBudget::requests(4),
                    deadline_ms: None,
                    role_id: None,
                    detach: false,
                    origin: TaskOrigin::ModelTaskSpawn,
                },
            )
            .await
            .expect("child spawns");
        let _ = receipt;
        let deadline = Instant::now() + Duration::from_secs(20);
        loop {
            let settled = tasks
                .list(&self.parent_turn)
                .into_iter()
                .any(|child| child.phase.is_terminal());
            if settled {
                break;
            }
            assert!(
                Instant::now() < deadline,
                "child never settled: {:?}",
                tasks.list(&self.parent_turn)
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        for index in 0..4_096 {
            std::fs::write(self.workspace.join(format!("a{index:04}.txt")), b"wall")
                .expect("seed wall");
        }
    }
}

impl Provider for MergeRoute {
    fn provider_id(&self) -> &str {
        "provider:merge-route"
    }
    fn default_model_id(&self) -> &str {
        "model:merge-route"
    }
    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits::declared(131_072, 8_192).expect("limits"))
    }
    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.model_limits().expect("limits"),
            CapabilityState::Unsupported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }
    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        // Record and answer without holding a lock across an await: the child spawned
        // below calls this same provider concurrently on another worker thread.
        self.requests
            .lock()
            .expect("requests")
            .push(request.clone());
        let review = request
            .messages
            .iter()
            .any(|message| message.text.contains("独立挑刺"));
        let child = request
            .messages
            .iter()
            .any(|message| message.text.contains("You are the Executor role"));
        if review {
            let outcome = ProviderOutcome {
                finish_reason: FinishReason::Stop,
                usage: Usage::reported(10, 5),
                text: FINDING.to_string(),
                reasoning: String::new(),
                tool_calls: Vec::new(),
                attempts: 1,
            };
            sink.on_text(&outcome.text);
            sink.on_usage(outcome.usage.clone());
            return Box::pin(async { Ok(outcome) });
        }
        if child {
            let index = self.child_requests.fetch_add(1, Ordering::SeqCst);
            let outcome = if index == 0 {
                let call = ToolCallDraft {
                    call_index: 0,
                    tool_name: "fs.write".into(),
                    arguments: json!({"path": "zzz-merged.txt", "content": "merged"}),
                };
                ProviderOutcome {
                    finish_reason: FinishReason::ToolUse,
                    usage: Usage::reported(10, 5),
                    text: String::new(),
                    reasoning: String::new(),
                    tool_calls: vec![call],
                    attempts: 1,
                }
            } else {
                ProviderOutcome {
                    finish_reason: FinishReason::Stop,
                    usage: Usage::reported(10, 5),
                    text: "child finished".into(),
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                }
            };
            let text = outcome.text.clone();
            sink.on_text(&text);
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            return Box::pin(async { Ok(outcome) });
        }
        Box::pin(async move {
            if !self.child_spawned.swap(true, Ordering::SeqCst) {
                self.seed_child_workspace_wall().await;
            }
            let outcome = self
                .parent_turns
                .lock()
                .expect("script")
                .pop_front()
                .expect("parent turn");
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_real_task_merge_writing_beyond_a_truncated_scan_invalidates_the_review() {
    let root = temp_root("merge");
    let workspace = root.join("workspace");
    let provider = Arc::new(MergeRoute::new("merge", &workspace, "session:parent"));
    let harness = open_harness("merge", &workspace, provider.clone(), false);
    *provider.harness.lock().expect("harness") = Some(Arc::downgrade(&harness));
    let report = tokio::time::timeout(
        Duration::from_secs(90),
        run_turn_once(&harness, "turn:merge"),
    )
    .await
    .expect("turn finishes");
    let merged = std::fs::read_to_string(workspace.join("zzz-merged.txt"));
    assert!(
        merged.is_ok(),
        "merged file missing; answer={:?} states={:?} codes={:?} children={} reviews={} requests={}",
        report.answer,
        report.terminal_state,
        report.reason_codes,
        harness.tasks().tree(&report.turn_id),
        review_requests(&provider.requests()),
        provider
            .requests()
            .iter()
            .map(|r| r
                .messages
                .iter()
                .map(|m| m.text.chars().take(80).collect::<String>())
                .collect::<Vec<_>>()
                .join(" | "))
            .collect::<Vec<_>>()
            .join("\n---\n")
    );
    assert_eq!(merged.expect("merged file"), "merged");
    assert_eq!(
        review_requests(&provider.requests()),
        1,
        "the real task.merge wrote a path the truncated scan never reached; direct committed \
         facts must invalidate the old candidate: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.answer,
        "revised",
        "{:?} requests={:?}",
        report.reason_codes,
        provider
            .requests()
            .iter()
            .map(|request| request
                .messages
                .iter()
                .map(|message| message.text.chars().take(60).collect::<String>())
                .collect::<Vec<_>>()
                .join(" | "))
            .collect::<Vec<_>>()
    );
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    let _ = std::fs::remove_dir_all(&root);
}
