//! Durable `FileObservation` recovery across restart, fork/rewind cuts, fish on/off and child
//! resume.
//!
//! The read ledger is process-local; the only durable proof that this session saw a file is
//! the pair of ToolCall/ToolResult records it wrote. Recovery projects those records into the
//! tool-layer ledger once per branch at turn start, never re-reads the disk to invent a past
//! read, and never restores repeat-read suppression.

use std::collections::{HashMap, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

use serde_json::{json, Value};

use pet_kernel::canonical::{payload_digest, sha256_digest};
use pet_kernel::event::{
    BranchReason, Category, EffectClass, FinishReason, ForkActor, Outcome, PairState, TargetKind,
    ToolCallPayload, ToolResultPayload, ToolTarget, VersionState,
};
use pet_kernel::ports::{
    BoxFut, CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
    ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{BranchForkRequest, NewEvent, Store, StoreOptions};

const PROFILE: &str = "profile:durable-file-observation";
const INSTANCE: &str = "instance:durable-file-observation";
const PROVIDER_ID: &str = "provider:durable-file-observation";
const MODEL_ID: &str = "model:durable-file-observation";
static NEXT: AtomicU64 = AtomicU64::new(0);

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-loop-durable-observation-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store opens")
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    session: String,
}

fn fixture(label: &str) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = open_store(&root);
    let session = format!(
        "session:durable-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    );
    Fixture {
        root,
        workspace,
        store,
        session,
    }
}

fn identity(backend: &str, session: &str, branch: &str, turn: &str) -> Identity {
    Identity::new(PROFILE, INSTANCE, 1, backend, session, branch).with_turn(turn)
}

fn restart(session: &str, branch: &str) {
    pet_tools::forget_session_for_tests(session);
    pet_loop::forget_file_observation_recovery_for_tests(session, branch);
}

struct Scripted {
    limits: ModelLimits,
    turns: Mutex<VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
    capabilities: ModelCapabilities,
}

impl Scripted {
    fn new(turns: Vec<ProviderOutcome>) -> Self {
        let limits = ModelLimits::declared(131_072, 4_096).expect("limits");
        Scripted {
            limits,
            turns: Mutex::new(turns.into()),
            requests: Mutex::new(Vec::new()),
            capabilities: ModelCapabilities::declared(
                limits,
                CapabilityState::Unsupported,
                CapabilityState::Supported,
                CapabilityState::Unknown,
            ),
        }
    }

    #[allow(dead_code)]
    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        PROVIDER_ID
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(self.capabilities)
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests.lock().expect("requests").push(request);
        Box::pin(async move {
            let outcome = self
                .turns
                .lock()
                .expect("script")
                .pop_front()
                .expect("the script answers every request");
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

fn text(answer: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(10, 5),
        text: answer.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

fn tool_call(name: &str, arguments: Value) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: name.to_string(),
            arguments,
        }],
        attempts: 1,
    }
}

fn control() -> TurnControl {
    TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    }
}

fn request_for(
    store: &Store,
    backend: &str,
    session: &str,
    branch: &str,
    turn_id: &str,
    submission_id: &str,
    content: &str,
) -> TurnRequest {
    let payload = json!({ "text": content });
    let turn = identity(backend, session, branch, turn_id);
    let dedup = DedupKey::from_identity(&turn, submission_id);
    let receipt_id = pet_store::derive_receipt_id(&dedup);
    let receipt = match store
        .accept_submission(&dedup, &payload, &receipt_id, None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("a fresh submission is accepted"),
    };
    TurnRequest {
        identity: turn,
        submission_id: submission_id.to_string(),
        receipt,
        payload_digest: payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: content.to_string(),
        verification: None,
        attachments: Vec::new(),
    }
}

async fn run_turn_inner(
    store: &Store,
    workspace: &Path,
    root: &Path,
    request: TurnRequest,
    script: Vec<ProviderOutcome>,
    fish: bool,
) {
    let provider = Arc::new(Scripted::new(script));
    let policy = PolicyConfig::for_workspace(&display(workspace), 1)
        .journal_root(&display(&root.join("store")));
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: PROVIDER_ID.to_string(),
            model_id: MODEL_ID.to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            fish_school_enabled: fish,
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(request, control())
        .await
        .expect("turn runs");
}

#[allow(clippy::too_many_arguments)]
async fn run_turn(
    store: &Store,
    workspace: &Path,
    root: &Path,
    session: &str,
    branch: &str,
    turn_id: &str,
    submission_id: &str,
    script: Vec<ProviderOutcome>,
    fish: bool,
) {
    run_turn_inner(
        store,
        workspace,
        root,
        request_for(
            store,
            "backend:local-harness",
            session,
            branch,
            turn_id,
            submission_id,
            "work",
        ),
        script,
        fish,
    )
    .await;
}

fn last_tool_result(
    store: &Store,
    session: &str,
    branch: &str,
    tool: &str,
) -> Option<ToolResultPayload> {
    let events = store
        .read_all_events(session, branch)
        .expect("branch events");
    let mut names: HashMap<String, String> = HashMap::new();
    let mut found = None;
    for event in events {
        match event.category {
            Category::ToolCall => {
                if let Ok(call) = serde_json::from_value::<ToolCallPayload>(event.payload.clone()) {
                    names.insert(call.operation_id, call.tool_name);
                }
            }
            Category::ToolResult => {
                if let Ok(result) =
                    serde_json::from_value::<ToolResultPayload>(event.payload.clone())
                {
                    let name = result
                        .tool_name
                        .clone()
                        .or_else(|| names.get(&result.operation_id).cloned());
                    if name.as_deref() == Some(tool) {
                        found = Some(result);
                    }
                }
            }
            _ => {}
        }
    }
    found
}

fn run_result_summary(result: &ToolResultPayload) -> String {
    format!(
        "outcome={:?} pair={:?} tool={:?} summary={:?}",
        result.outcome, result.pair_state, result.tool_name, result.summary
    )
}

// ---------------------------------------------------------------------------
// restart + external modification + disk is not history
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn restart_recovers_read_observation_for_edit_and_scans_once_per_process() {
    let fx = fixture("restart-read");
    let branch = "branch:main";
    let file = fx.workspace.join("note.txt");
    std::fs::write(&file, "alpha\nbeta\n").expect("fixture");
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:read",
        "submission:read",
        vec![
            tool_call("fs.read", json!({"path": display(&file)})),
            text("read it"),
        ],
        false,
    )
    .await;
    let read = last_tool_result(&fx.store, &fx.session, branch, "fs.read").expect("read result");
    assert_eq!(
        read.outcome,
        Outcome::Succeeded,
        "{}",
        run_result_summary(&read)
    );
    assert_eq!(
        pet_loop::file_observation_recovery_runs(&fx.session, branch),
        1,
        "the first turn runs the one-shot recovery"
    );

    restart(&fx.session, branch);
    drop(fx.store);
    let reopened = open_store(&fx.root);
    run_turn(
        &reopened,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:edit",
        "submission:edit",
        vec![
            tool_call(
                "fs.edit",
                json!({"path": display(&file), "oldText": "beta", "newText": "BETA"}),
            ),
            text("edited"),
        ],
        false,
    )
    .await;
    let edit = last_tool_result(&reopened, &fx.session, branch, "fs.edit").expect("edit result");
    assert_eq!(
        edit.outcome,
        Outcome::Succeeded,
        "{}",
        run_result_summary(&edit)
    );
    assert_eq!(
        std::fs::read_to_string(&file).expect("edited file"),
        "alpha\nBETA\n"
    );
    assert_eq!(
        pet_loop::file_observation_recovery_runs(&fx.session, branch),
        1,
        "the restarted process recovers once"
    );

    run_turn(
        &reopened,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:next",
        "submission:next",
        vec![text("done")],
        false,
    )
    .await;
    assert_eq!(
        pet_loop::file_observation_recovery_runs(&fx.session, branch),
        1,
        "a later turn in the same process does not rescan history"
    );
    let _ = std::fs::remove_dir_all(&fx.root);
}

#[tokio::test(flavor = "multi_thread")]
async fn restart_recovers_partial_read_and_keeps_the_range_incomplete() {
    let fx = fixture("partial-read");
    let branch = "branch:main";
    let file = fx.workspace.join("note.txt");
    std::fs::write(&file, "one\ntwo\nthree\n").expect("fixture");
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:read",
        "submission:read",
        vec![
            tool_call("fs.read", json!({"path": display(&file), "startLine": 2})),
            text("read tail"),
        ],
        false,
    )
    .await;
    let read = last_tool_result(&fx.store, &fx.session, branch, "fs.read").expect("read result");
    assert_eq!(
        read.outcome,
        Outcome::Succeeded,
        "{}",
        run_result_summary(&read)
    );
    assert_eq!(
        read.truncated,
        Some(false),
        "a middle-to-EOF read reports truncated=false; recovery must not trust that alone"
    );

    restart(&fx.session, branch);
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:edit",
        "submission:edit",
        vec![
            tool_call(
                "fs.edit",
                json!({"path": display(&file), "oldText": "two", "newText": "TWO"}),
            ),
            text("edited"),
        ],
        false,
    )
    .await;
    let edit = last_tool_result(&fx.store, &fx.session, branch, "fs.edit").expect("edit result");
    assert_eq!(
        edit.outcome,
        Outcome::Succeeded,
        "{}",
        run_result_summary(&edit)
    );
    let summary = edit.summary.as_deref().unwrap_or_default();
    assert!(
        summary.contains("earlier read returned only a prefix"),
        "range incompleteness must survive restart: {summary}"
    );
    assert_eq!(
        std::fs::read_to_string(&file).expect("edited file"),
        "one\nTWO\nthree\n"
    );
    let _ = std::fs::remove_dir_all(&fx.root);
}

#[tokio::test(flavor = "multi_thread")]
async fn restart_external_change_still_fails_the_stale_revision_check() {
    let fx = fixture("stale");
    let branch = "branch:main";
    let file = fx.workspace.join("note.txt");
    std::fs::write(&file, "alpha\nbeta\n").expect("fixture");
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:read",
        "submission:read",
        vec![
            tool_call("fs.read", json!({"path": display(&file)})),
            text("read it"),
        ],
        false,
    )
    .await;
    restart(&fx.session, branch);
    std::fs::write(&file, "alpha\nbeta\nexternal\n").expect("external change");
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:edit",
        "submission:edit",
        vec![
            tool_call(
                "fs.edit",
                json!({"path": display(&file), "oldText": "beta", "newText": "BETA"}),
            ),
            text("done"),
        ],
        false,
    )
    .await;
    let edit = last_tool_result(&fx.store, &fx.session, branch, "fs.edit").expect("edit result");
    assert_eq!(
        edit.outcome,
        Outcome::Failed,
        "{}",
        run_result_summary(&edit)
    );
    assert!(
        edit.summary
            .as_deref()
            .unwrap_or_default()
            .contains("changed since"),
        "the recovered old revision must still catch an external change: {edit:?}"
    );
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "alpha\nbeta\nexternal\n"
    );
    let _ = std::fs::remove_dir_all(&fx.root);
}

#[tokio::test(flavor = "multi_thread")]
async fn disk_content_after_restart_is_never_mistaken_for_a_past_read() {
    let fx = fixture("disk-not-history");
    let branch = "branch:main";
    let file = fx.workspace.join("note.txt");
    std::fs::write(&file, "alpha\nbeta\n").expect("fixture on disk");
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:edit",
        "submission:edit",
        vec![
            tool_call(
                "fs.edit",
                json!({"path": display(&file), "oldText": "beta", "newText": "BETA"}),
            ),
            text("done"),
        ],
        false,
    )
    .await;
    let edit = last_tool_result(&fx.store, &fx.session, branch, "fs.edit").expect("edit result");
    assert_eq!(
        edit.outcome,
        Outcome::NotStarted,
        "{}",
        run_result_summary(&edit)
    );
    assert!(
        edit.summary
            .as_deref()
            .unwrap_or_default()
            .contains("needs a prior fs.read"),
        "disk bytes are not a durable observation: {edit:?}"
    );
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "alpha\nbeta\n"
    );
    let _ = std::fs::remove_dir_all(&fx.root);
}

// ---------------------------------------------------------------------------
// doc.read -> doc.replace precondition
// ---------------------------------------------------------------------------

fn docx_fixture(name: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../pet-tools/tests/fixtures")
        .join(name)
}

#[tokio::test(flavor = "multi_thread")]
async fn restart_recovers_doc_replace_precondition() {
    let fx = fixture("doc-restart");
    let branch = "branch:main";
    let doc = fx.workspace.join("report.docx");
    std::fs::copy(docx_fixture("report.docx"), &doc).expect("fixture copy");
    let before = std::fs::read(&doc).expect("bytes");
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:doc-read",
        "submission:doc-read",
        vec![
            tool_call("doc.read", json!({"path": display(&doc)})),
            text("read doc"),
        ],
        false,
    )
    .await;
    let read = last_tool_result(&fx.store, &fx.session, branch, "doc.read").expect("doc read");
    assert_eq!(
        read.outcome,
        Outcome::Succeeded,
        "{}",
        run_result_summary(&read)
    );

    restart(&fx.session, branch);
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:doc-replace",
        "submission:doc-replace",
        vec![
            tool_call(
                "doc.replace",
                json!({
                    "path": display(&doc),
                    "oldText": "待补完的实验数据",
                    "newText": "已完成的数据"
                }),
            ),
            text("replaced"),
        ],
        false,
    )
    .await;
    let replace =
        last_tool_result(&fx.store, &fx.session, branch, "doc.replace").expect("doc replace");
    assert_eq!(
        replace.outcome,
        Outcome::Succeeded,
        "{}",
        run_result_summary(&replace)
    );
    assert_ne!(std::fs::read(&doc).expect("bytes"), before);
    let _ = std::fs::remove_dir_all(&fx.root);
}

#[tokio::test(flavor = "multi_thread")]
async fn restart_doc_replace_still_refuses_an_externally_changed_document() {
    let fx = fixture("doc-stale");
    let branch = "branch:main";
    let doc = fx.workspace.join("report.docx");
    std::fs::copy(docx_fixture("report.docx"), &doc).expect("fixture copy");
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:doc-read",
        "submission:doc-read",
        vec![
            tool_call("doc.read", json!({"path": display(&doc)})),
            text("read doc"),
        ],
        false,
    )
    .await;
    restart(&fx.session, branch);
    std::fs::copy(docx_fixture("duplicate.docx"), &doc).expect("external replacement");
    let external = std::fs::read(&doc).expect("bytes");
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:doc-replace",
        "submission:doc-replace",
        vec![
            tool_call(
                "doc.replace",
                json!({
                    "path": display(&doc),
                    "oldText": "待补完的实验数据",
                    "newText": "已完成的数据"
                }),
            ),
            text("done"),
        ],
        false,
    )
    .await;
    let replace =
        last_tool_result(&fx.store, &fx.session, branch, "doc.replace").expect("doc replace");
    assert_eq!(
        replace.outcome,
        Outcome::Failed,
        "{}",
        run_result_summary(&replace)
    );
    assert!(
        replace
            .summary
            .as_deref()
            .unwrap_or_default()
            .contains("changed since")
            || replace
                .summary
                .as_deref()
                .unwrap_or_default()
                .contains("revision"),
        "document staleness must compare against the recovered revision: {replace:?}"
    );
    assert_eq!(std::fs::read(&doc).expect("bytes"), external);
    let _ = std::fs::remove_dir_all(&fx.root);
}

// ---------------------------------------------------------------------------
// write/edit observations survive restart too
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn write_and_edit_observations_survive_restart() {
    let fx = fixture("write-edit-restart");
    let branch = "branch:main";
    let file = fx.workspace.join("note.txt");
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:write",
        "submission:write",
        vec![
            tool_call(
                "fs.write",
                json!({"path": display(&file), "content": "alpha\nbeta\n"}),
            ),
            text("wrote"),
        ],
        false,
    )
    .await;
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:edit-1",
        "submission:edit-1",
        vec![
            tool_call(
                "fs.edit",
                json!({"path": display(&file), "oldText": "beta", "newText": "BETA"}),
            ),
            text("edited"),
        ],
        false,
    )
    .await;
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "alpha\nBETA\n"
    );

    restart(&fx.session, branch);
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:edit-2",
        "submission:edit-2",
        vec![
            tool_call(
                "fs.edit",
                json!({"path": display(&file), "oldText": "BETA", "newText": "Gamma"}),
            ),
            text("edited again"),
        ],
        false,
    )
    .await;
    let edit = last_tool_result(&fx.store, &fx.session, branch, "fs.edit").expect("edit result");
    assert_eq!(
        edit.outcome,
        Outcome::Succeeded,
        "{}",
        run_result_summary(&edit)
    );
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "alpha\nGamma\n"
    );
    let _ = std::fs::remove_dir_all(&fx.root);
}

// ---------------------------------------------------------------------------
// fork / rewind cuts
// ---------------------------------------------------------------------------

fn fork_at(
    store: &Store,
    session: &str,
    parent: &str,
    anchor_turn: &str,
    child: &str,
    reason: BranchReason,
    event_id: &str,
) {
    let events = store
        .read_all_events(session, parent)
        .expect("parent events");
    let anchor = events
        .into_iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.identity.turn_id.as_deref() == Some(anchor_turn)
        })
        .expect("anchor intent");
    let parent_identity = identity("backend:local-harness", session, parent, anchor_turn);
    let request = match reason {
        BranchReason::Undo => BranchForkRequest::recall(
            &parent_identity,
            event_id,
            child,
            anchor_turn,
            &anchor.event_id,
        ),
        other => BranchForkRequest {
            event_id: event_id.to_string(),
            identity: parent_identity,
            branch_id: child.to_string(),
            from_turn_id: anchor_turn.to_string(),
            anchor_event_id: anchor.event_id.clone(),
            reason: other,
            actor: ForkActor::User,
            recorded_at: None,
        },
    };
    store.record_branch_fork(request).expect("fork declaration");
}

async fn cut_case(label: &str, reason: BranchReason, inherit_read: bool) {
    let fx = fixture(label);
    let parent = "branch:parent";
    let child = "branch:child";
    let file = fx.workspace.join("note.txt");
    std::fs::write(&file, "alpha\nbeta\n").expect("fixture");

    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        parent,
        "turn:parent-start",
        "submission:parent-start",
        vec![text("start")],
        false,
    )
    .await;
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        parent,
        "turn:anchor-before",
        "submission:anchor-before",
        vec![text("anchor before")],
        false,
    )
    .await;
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        parent,
        "turn:parent-read",
        "submission:parent-read",
        vec![
            tool_call("fs.read", json!({"path": display(&file)})),
            text("read"),
        ],
        false,
    )
    .await;
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        parent,
        "turn:anchor-after",
        "submission:anchor-after",
        vec![text("anchor after")],
        false,
    )
    .await;

    let (anchor_turn, event_id) = if inherit_read {
        ("turn:anchor-after", "event:fork-after")
    } else {
        ("turn:anchor-before", "event:fork-before")
    };
    fork_at(
        &fx.store,
        &fx.session,
        parent,
        anchor_turn,
        child,
        reason,
        event_id,
    );
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        child,
        "turn:child-edit",
        "submission:child-edit",
        vec![
            tool_call(
                "fs.edit",
                json!({"path": display(&file), "oldText": "beta", "newText": "BETA"}),
            ),
            text("done"),
        ],
        false,
    )
    .await;
    let edit = last_tool_result(&fx.store, &fx.session, child, "fs.edit").expect("child edit");
    if inherit_read {
        assert_eq!(
            edit.outcome,
            Outcome::Succeeded,
            "{label}: {}",
            run_result_summary(&edit)
        );
        assert_eq!(
            std::fs::read_to_string(&file).expect("file"),
            "alpha\nBETA\n"
        );
    } else {
        assert_eq!(
            edit.outcome,
            Outcome::NotStarted,
            "{label}: {}",
            run_result_summary(&edit)
        );
        assert!(
            edit.summary
                .as_deref()
                .unwrap_or_default()
                .contains("needs a prior fs.read"),
            "{label}: {edit:?}"
        );
        assert_eq!(
            std::fs::read_to_string(&file).expect("file"),
            "alpha\nbeta\n"
        );
    }
    let _ = std::fs::remove_dir_all(&fx.root);
}

#[tokio::test(flavor = "multi_thread")]
async fn fork_cut_takes_only_the_effective_ancestor_prefix() {
    cut_case("fork-inherit", BranchReason::ManualFork, true).await;
    cut_case("fork-exclude", BranchReason::ManualFork, false).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn rewind_cut_takes_only_the_effective_ancestor_prefix() {
    cut_case("rewind-inherit", BranchReason::Undo, true).await;
    cut_case("rewind-exclude", BranchReason::Undo, false).await;
}

// ---------------------------------------------------------------------------
// legacy incomplete records
// ---------------------------------------------------------------------------

fn append_legacy_read(
    store: &Store,
    session: &str,
    branch: &str,
    path: &Path,
    revision: Option<String>,
    with_arguments: bool,
    result_truncated: Option<bool>,
) {
    let index = NEXT.fetch_add(1, Ordering::SeqCst);
    let operation = format!("operation:legacy-{index}");
    let id = identity("backend:local-harness", session, branch, "turn:legacy")
        .with_operation(&operation);
    let arguments = json!({"path": display(path)});
    let digest = payload_digest(&arguments).expect("arguments digest");
    let arguments_ref = with_arguments.then(|| {
        store
            .put_blob(arguments.to_string().as_bytes())
            .expect("arguments blob")
    });
    let target = match revision {
        Some(version) => ToolTarget {
            target_kind: TargetKind::File,
            normalized_target: Some(display(path)),
            version_state: Some(VersionState::Present),
            target_version: Some(Some(version)),
        },
        None => ToolTarget {
            target_kind: TargetKind::File,
            normalized_target: Some(display(path)),
            version_state: None,
            target_version: None,
        },
    };
    let call = ToolCallPayload {
        operation_id: operation.clone(),
        tool_name: "fs.read".to_string(),
        tool_implementation_version: "1".to_string(),
        arguments_digest: digest,
        arguments_ref,
        effect_class: EffectClass::Read,
        declared_read_only: Some(true),
        declared_concurrent_safe: Some(true),
        timeout_ms: None,
        max_output_bytes: None,
        effective_cwd: None,
        target,
    };
    let result = ToolResultPayload {
        operation_id: operation.clone(),
        outcome: Outcome::Succeeded,
        pair_state: PairState::Paired,
        tool_name: None,
        target: None,
        output_ref: None,
        output_digest: None,
        summary: Some("read the file".to_string()),
        exit_code: None,
        error_class: None,
        truncated: result_truncated,
        execution_quiescent: Some(true),
        late_notice: None,
        media: None,
        artifacts: None,
        plan_revision: None,
    };
    let events = vec![
        NewEvent::new(
            format!("event:legacy-call-{index}"),
            Category::ToolCall,
            &id,
            serde_json::to_value(call).expect("call payload"),
        ),
        NewEvent::new(
            format!("event:legacy-result-{index}"),
            Category::ToolResult,
            &id,
            serde_json::to_value(result).expect("result payload"),
        ),
    ];
    let written = store.append_events(events).expect("legacy events");
    let sequence = written.last().map(|event| event.sequence).unwrap_or(0);
    if sequence > 0 {
        store
            .publish_through(session, branch, sequence)
            .expect("publish legacy events");
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn legacy_incomplete_read_records_still_require_a_prior_read() {
    let body = "alpha\nbeta\n";
    let revision = sha256_digest(body.as_bytes());
    let cases: [(&str, Option<String>, bool, Option<bool>); 3] = [
        ("no-revision", None, true, Some(false)),
        ("no-arguments", Some(revision.clone()), false, Some(false)),
        ("no-truncated-flag", Some(revision), true, None),
    ];
    for (label, revision, with_arguments, truncated) in cases {
        let fx = fixture(label);
        let branch = "branch:main";
        let file = fx.workspace.join("note.txt");
        std::fs::write(&file, body).expect("fixture");
        append_legacy_read(
            &fx.store,
            &fx.session,
            branch,
            &file,
            revision,
            with_arguments,
            truncated,
        );
        run_turn(
            &fx.store,
            &fx.workspace,
            &fx.root,
            &fx.session,
            branch,
            "turn:edit",
            "submission:edit",
            vec![
                tool_call(
                    "fs.edit",
                    json!({"path": display(&file), "oldText": "beta", "newText": "BETA"}),
                ),
                text("done"),
            ],
            false,
        )
        .await;
        let edit = last_tool_result(&fx.store, &fx.session, branch, "fs.edit").expect("edit");
        assert_eq!(
            edit.outcome,
            Outcome::NotStarted,
            "{label}: {}",
            run_result_summary(&edit)
        );
        assert!(
            edit.summary
                .as_deref()
                .unwrap_or_default()
                .contains("needs a prior fs.read"),
            "{label}: {edit:?}"
        );
        assert_eq!(std::fs::read_to_string(&file).expect("file"), body);
        let _ = std::fs::remove_dir_all(&fx.root);
    }
}

// ---------------------------------------------------------------------------
// fish school on/off and child resume
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn fish_school_on_and_off_recover_the_same_way() {
    for (label, fish) in [("fish-off", false), ("fish-on", true)] {
        let fx = fixture(label);
        let branch = "branch:main";
        let file = fx.workspace.join("note.txt");
        std::fs::write(&file, "alpha\nbeta\n").expect("fixture");
        run_turn(
            &fx.store,
            &fx.workspace,
            &fx.root,
            &fx.session,
            branch,
            "turn:read",
            "submission:read",
            vec![
                tool_call("fs.read", json!({"path": display(&file)})),
                text("read it"),
            ],
            fish,
        )
        .await;
        restart(&fx.session, branch);
        run_turn(
            &fx.store,
            &fx.workspace,
            &fx.root,
            &fx.session,
            branch,
            "turn:edit",
            "submission:edit",
            vec![
                tool_call(
                    "fs.edit",
                    json!({"path": display(&file), "oldText": "beta", "newText": "BETA"}),
                ),
                text("edited"),
            ],
            fish,
        )
        .await;
        let edit =
            last_tool_result(&fx.store, &fx.session, branch, "fs.edit").expect("edit result");
        assert_eq!(
            edit.outcome,
            Outcome::Succeeded,
            "{label}: {}",
            run_result_summary(&edit)
        );
        assert_eq!(
            std::fs::read_to_string(&file).expect("file"),
            "alpha\nBETA\n"
        );
        let _ = std::fs::remove_dir_all(&fx.root);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn resumed_child_recovers_its_own_read_observation() {
    let fx = fixture("child-resume");
    let branch = "branch:child";
    let child_session = format!("{}--child", fx.session);
    let file = fx.workspace.join("note.txt");
    std::fs::write(&file, "alpha\nbeta\n").expect("fixture");
    run_turn_inner(
        &fx.store,
        &fx.workspace,
        &fx.root,
        request_for(
            &fx.store,
            "backend:child",
            &child_session,
            branch,
            "turn:child-run-0",
            "submission:child-run-0",
            "work",
        ),
        vec![
            tool_call("fs.read", json!({"path": display(&file)})),
            text("read it"),
        ],
        false,
    )
    .await;
    let read = last_tool_result(&fx.store, &child_session, branch, "fs.read").expect("read result");
    assert_eq!(
        read.outcome,
        Outcome::Succeeded,
        "{}",
        run_result_summary(&read)
    );

    restart(&child_session, branch);
    run_turn_inner(
        &fx.store,
        &fx.workspace,
        &fx.root,
        request_for(
            &fx.store,
            "backend:child",
            &child_session,
            branch,
            "turn:child-run-1",
            "submission:child-run-1",
            "work",
        ),
        vec![
            tool_call(
                "fs.edit",
                json!({"path": display(&file), "oldText": "beta", "newText": "BETA"}),
            ),
            text("edited"),
        ],
        false,
    )
    .await;
    let edit = last_tool_result(&fx.store, &child_session, branch, "fs.edit").expect("edit result");
    assert_eq!(
        edit.outcome,
        Outcome::Succeeded,
        "{}",
        run_result_summary(&edit)
    );
    assert_eq!(
        std::fs::read_to_string(&file).expect("file"),
        "alpha\nBETA\n"
    );
    assert_eq!(
        pet_loop::file_observation_recovery_runs(&child_session, branch),
        1,
        "the resumed child recovers once for its branch"
    );
    let _ = std::fs::remove_dir_all(&fx.root);
}

// ---------------------------------------------------------------------------
// one-shot recovery: no full-history scan every turn
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn one_shot_recovery_avoids_rescanning_history_every_turn() {
    let fx = fixture("one-shot");
    let branch = "branch:main";
    let file = fx.workspace.join("note.txt");
    let body = "alpha\nbeta\n";
    std::fs::write(&file, body).expect("fixture");
    let revision = sha256_digest(body.as_bytes());
    let arguments = json!({"path": display(&file)});
    let arguments_digest = payload_digest(&arguments).expect("arguments digest");
    let arguments_ref = fx
        .store
        .put_blob(arguments.to_string().as_bytes())
        .expect("arguments blob");
    let pairs = 300usize;
    let mut events = Vec::with_capacity(pairs * 2);
    for index in 0..pairs {
        let operation = format!("operation:perf-{index}");
        let id = identity("backend:local-harness", &fx.session, branch, "turn:perf")
            .with_operation(&operation);
        let call = ToolCallPayload {
            operation_id: operation.clone(),
            tool_name: "fs.read".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments_digest: arguments_digest.clone(),
            arguments_ref: Some(arguments_ref.clone()),
            effect_class: EffectClass::Read,
            declared_read_only: Some(true),
            declared_concurrent_safe: Some(true),
            timeout_ms: None,
            max_output_bytes: None,
            effective_cwd: None,
            target: ToolTarget {
                target_kind: TargetKind::File,
                normalized_target: Some(display(&file)),
                version_state: Some(VersionState::Present),
                target_version: Some(Some(revision.clone())),
            },
        };
        let result = ToolResultPayload {
            operation_id: operation,
            outcome: Outcome::Succeeded,
            pair_state: PairState::Paired,
            tool_name: None,
            target: None,
            output_ref: None,
            output_digest: None,
            summary: Some("read the file".to_string()),
            exit_code: None,
            error_class: None,
            truncated: Some(false),
            execution_quiescent: Some(true),
            late_notice: None,
            media: None,
            artifacts: None,
            plan_revision: None,
        };
        events.push(NewEvent::new(
            format!("event:perf-call-{index}"),
            Category::ToolCall,
            &id,
            serde_json::to_value(call).expect("call payload"),
        ));
        events.push(NewEvent::new(
            format!("event:perf-result-{index}"),
            Category::ToolResult,
            &id,
            serde_json::to_value(result).expect("result payload"),
        ));
    }
    let event_count = events.len();
    let written = fx.store.append_events(events).expect("synthetic history");
    let sequence = written.last().map(|event| event.sequence).unwrap_or(0);
    fx.store
        .publish_through(&fx.session, branch, sequence)
        .expect("publish synthetic history");

    let projected_at = Instant::now();
    let projected = fx
        .store
        .durable_file_observations(&fx.session, branch)
        .expect("durable projection");
    let projection_ms = projected_at.elapsed().as_millis();
    assert_eq!(projected.len(), 1, "one path yields one latest observation");
    assert_eq!(projected[0].revision, revision);
    assert_eq!(projected[0].source_operation, "fs.read");

    // A restarted process recovers this history once, at the first turn.
    let recovery_turn_at = Instant::now();
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:recover-edit",
        "submission:recover-edit",
        vec![
            tool_call(
                "fs.edit",
                json!({"path": display(&file), "oldText": "beta", "newText": "BETA"}),
            ),
            text("edited"),
        ],
        false,
    )
    .await;
    let recovery_turn = recovery_turn_at.elapsed();
    let edit = last_tool_result(&fx.store, &fx.session, branch, "fs.edit").expect("edit result");
    assert_eq!(
        edit.outcome,
        Outcome::Succeeded,
        "{}",
        run_result_summary(&edit)
    );
    assert_eq!(
        pet_loop::file_observation_recovery_runs(&fx.session, branch),
        1
    );

    let next_turn_at = Instant::now();
    run_turn(
        &fx.store,
        &fx.workspace,
        &fx.root,
        &fx.session,
        branch,
        "turn:next",
        "submission:next",
        vec![text("done")],
        false,
    )
    .await;
    let next_turn = next_turn_at.elapsed();
    assert_eq!(
        pet_loop::file_observation_recovery_runs(&fx.session, branch),
        1,
        "a second turn must not rescan the history"
    );
    println!(
        "durable file observation recovery: {event_count} events -> {} observation(s); direct projection {projection_ms} ms; restart edit turn {recovery_turn:?}; next turn {next_turn:?}; recovery runs {}",
        projected.len(),
        pet_loop::file_observation_recovery_runs(&fx.session, branch)
    );
    let _ = std::fs::remove_dir_all(&fx.root);
}
