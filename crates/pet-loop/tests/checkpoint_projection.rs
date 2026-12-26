//! A checkpoint assembly is a draft, not a dispatched request.
//!
//! The regression this pins: a formal Round dispatch freezes the tool results it sent, so a
//! later identical read cannot turn an already-sent read into a superseded stub. A checkpoint
//! builds its own context first; when it answers `continue`, the next Round is assembled after
//! that draft replaced the turn's last assembly. The dispatched projection must survive the
//! draft, or the next assembly compares against the turn-start baseline (or nothing), recomputes
//! supersession over the whole turn, and rewrites bytes the endpoint already saw.

use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, FinishReason};
use pet_kernel::ports::{
    BoxFut, CapabilityState, ChatMessage, ModelCapabilities, ModelLimits, PermissionMode, Provider,
    ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, Role, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};

const SESSION: &str = "session:checkpoint-projection";
const BRANCH: &str = "branch:checkpoint-projection";
const PROFILE: &str = "profile:checkpoint-projection";
const INSTANCE: &str = "instance:checkpoint-projection";

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-checkpoint-projection-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

struct Scripted {
    limits: ModelLimits,
    turns: Mutex<std::collections::VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
    capabilities: ModelCapabilities,
}

impl Scripted {
    fn new(limits: ModelLimits, turns: Vec<ProviderOutcome>) -> Self {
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

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        "provider:checkpoint-projection"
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

fn outcome(
    finish_reason: FinishReason,
    text: &str,
    tool_calls: Vec<ToolCallDraft>,
    usage: Usage,
) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason,
        usage,
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls,
        attempts: 1,
    }
}

fn text(answer: &str) -> ProviderOutcome {
    outcome(
        FinishReason::Stop,
        answer,
        Vec::new(),
        Usage::reported(10, 5),
    )
}

fn read_call(path: &str, input_tokens: u64) -> ProviderOutcome {
    outcome(
        FinishReason::ToolUse,
        "",
        vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.read".to_string(),
            arguments: serde_json::json!({ "path": path }),
        }],
        Usage::reported(input_tokens, 5),
    )
}

fn checkpoint_response(status: &str, reason: &str, next_step: Option<&str>) -> ProviderOutcome {
    let payload = match next_step {
        Some(step) => serde_json::json!({
            "status": status,
            "reason": reason,
            "next_step": step,
        }),
        None => serde_json::json!({ "status": status, "reason": reason }),
    };
    text(&payload.to_string())
}

fn runner(
    store: Store,
    provider: Arc<Scripted>,
    workspace: &std::path::Path,
    root: &std::path::Path,
    checkpoints: bool,
) -> TurnRunner {
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    TurnRunner::new(
        store,
        provider,
        pet_tools::registry(workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:checkpoint-projection".to_string(),
            model_id: "model:checkpoint-projection".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            turn_checkpoints: checkpoints,
            ..LoopConfig::default()
        },
    )
}

fn request_for(store: &Store, turn_id: &str, submission_id: &str, content: &str) -> TurnRequest {
    let payload = serde_json::json!({ "text": content });
    let identity = Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(turn_id);
    let dedup = DedupKey::from_identity(&identity, submission_id);
    let receipt_id = pet_store::derive_receipt_id(&dedup);
    let receipt = match store
        .accept_submission(&dedup, &payload, &receipt_id, None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("a fresh submission is accepted"),
    };
    TurnRequest {
        identity,
        submission_id: submission_id.to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: content.to_string(),
        verification: None,
        attachments: Vec::new(),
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

fn long_file() -> String {
    let mut text = String::new();
    for line in 1..=250 {
        text.push_str(&format!(
            "line {line:04}: a long ledger entry that must stay verbatim once it was sent\n"
        ));
    }
    text
}

fn tool_messages(request: &ProviderRequest) -> Vec<&ChatMessage> {
    request
        .messages
        .iter()
        .filter(|message| message.role == Role::Tool)
        .collect()
}

fn history_through_last_tool(request: &ProviderRequest) -> &[ChatMessage] {
    let last = request
        .messages
        .iter()
        .rposition(|message| message.role == Role::Tool)
        .expect("the request carries tool history");
    &request.messages[..=last]
}

fn context_projections(store: &Store) -> Vec<serde_json::Value> {
    store
        .read_all_events(SESSION, BRANCH)
        .expect("read events")
        .into_iter()
        .filter(|event| event.category == Category::ContextProjection)
        .map(|event| event.payload)
        .collect()
}

fn assert_not_rewritten(text: &str) {
    assert!(
        !text.contains("replaced by the later read"),
        "an already-dispatched read was rewritten as a superseded stub: {text}"
    );
}

fn assert_not_superseded(text: &str) {
    assert_not_rewritten(text);
    assert!(
        text.contains("line 0001:"),
        "the full body lost its first line: {text}"
    );
    assert!(
        text.contains("line 0250:"),
        "the full body lost its last line: {text}"
    );
}

/// Repeated long read -> formal answer -> checkpoint Continue -> the next assembly.
///
/// The first read is already on the wire in Round 2; the second read of the same window
/// arrives before the model's final answer. Round 3, the checkpoint request, and Round 4
/// must carry the same history byte for byte, and Round 4's guard must compare against
/// Round 3's projection (the last formal dispatch), not the checkpoint draft or the empty
/// turn-start baseline.
#[tokio::test(flavor = "multi_thread")]
async fn a_checkpoint_continue_keeps_the_last_dispatched_prefix_frozen() {
    let root = temp_root("checkpoint-continue");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("ledger.txt"), long_file()).expect("seed ledger");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1))
        .expect("store opens");
    let limits = ModelLimits::declared(131_072, 4_096).expect("limits");
    let provider = Arc::new(Scripted::new(
        limits,
        vec![
            read_call("ledger.txt", 10),
            read_call("ledger.txt", 10),
            text("finished after two reads"),
            checkpoint_response(
                "continue",
                "the user still needs an answer",
                Some("answer now"),
            ),
            text("finished after the checkpoint"),
            checkpoint_response("done", "the task is complete", None),
        ],
    ));
    let runner = runner(store.clone(), provider.clone(), &workspace, &root, true);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:checkpoint-continue",
                "submission:checkpoint-continue",
                "read ledger.txt twice and report it",
            ),
            control(),
        )
        .await
        .expect("the turn runs");
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::DeliveredUnverified
    );

    let requests = provider.requests();
    assert_eq!(
        requests.len(),
        6,
        "R1, R2, R3, checkpoint, R4, closing checkpoint"
    );
    assert_eq!(
        requests[3]
            .messages
            .last()
            .expect("checkpoint instruction")
            .role,
        Role::System
    );
    let round3 = &requests[2];
    let checkpoint = &requests[3];
    let round4 = &requests[4];

    let r3_history = history_through_last_tool(round3);
    assert_eq!(
        history_through_last_tool(checkpoint),
        r3_history,
        "the checkpoint assembly must carry the dispatched history verbatim"
    );
    assert_eq!(
        history_through_last_tool(round4),
        r3_history,
        "the assembly after checkpoint Continue must not rewrite bytes the endpoint already saw"
    );

    let r1_from_round2 = tool_messages(&requests[1])[0];
    assert_not_superseded(&r1_from_round2.text);
    let r3_tools = tool_messages(round3);
    assert_eq!(r3_tools.len(), 2, "both reads are in Round 3");
    assert_eq!(
        r3_tools[0], r1_from_round2,
        "Round 3 keeps the first read verbatim"
    );
    assert_not_superseded(&r3_tools[0].text);
    assert_not_rewritten(&r3_tools[1].text);
    assert_eq!(
        tool_messages(round4)[0],
        r1_from_round2,
        "Round 4's first read is frozen"
    );

    let projections = context_projections(&store);
    assert_eq!(
        projections.len(),
        4,
        "one ContextProjection per formal Round dispatch"
    );
    let p3 = &projections[2];
    let p4 = &projections[3];
    assert_eq!(
        p4["assertion"]["previousProjectionId"], p3["projection"]["projectionId"],
        "Round 4 must compare against Round 3, the last formal dispatch"
    );
    assert_eq!(p4["baselineSource"], "process");
    assert_eq!(p4["assertion"]["verdict"], "ok");
    let p3_records = p3["projection"]["prefixRecords"]
        .as_array()
        .expect("records");
    let p4_records = p4["projection"]["prefixRecords"]
        .as_array()
        .expect("records");
    assert_eq!(
        &p4_records[..p3_records.len()],
        &p3_records[..],
        "Round 4 extends Round 3's records with the same frozen wire digests"
    );
    let first_read = p4_records
        .iter()
        .find(|record| record["kind"] == "tool_result")
        .expect("the first tool result record");
    assert!(first_read.get("supersededBy").is_none(), "{first_read}");

    let _ = std::fs::remove_dir_all(&root);
}

/// The in-round second `build_context` (the anchor says over -> force fold) is also a draft.
///
/// It inherits the cut/revision from the draft it follows, but its guard comparison and its
/// frozen records still come from the last formal Round dispatch -- not from the first draft,
/// which has never been on the wire.
#[tokio::test(flavor = "multi_thread")]
async fn a_second_build_context_in_the_same_round_keeps_the_dispatched_baseline() {
    let root = temp_root("second-build");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("ledger.txt"), long_file()).expect("seed ledger");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1))
        .expect("store opens");
    let limits = ModelLimits::declared(131_072, 4_096).expect("limits");

    let prior_provider = Arc::new(Scripted::new(
        limits,
        vec![text(
            "An earlier turn established the session history this turn may fold.",
        )],
    ));
    let prior_runner = runner(store.clone(), prior_provider, &workspace, &root, false);
    prior_runner
        .run_turn(
            request_for(
                &store,
                "turn:second-build-prior",
                "submission:second-build-prior",
                "earlier ask",
            ),
            control(),
        )
        .await
        .expect("the prior turn runs");

    let provider = Arc::new(Scripted::new(
        limits,
        vec![
            read_call("ledger.txt", 10),
            read_call("ledger.txt", limits.context_window),
            text("a deterministic summary fallback is kept when this answer is not adopted"),
            text("finished after the forced fold"),
            checkpoint_response("done", "the task is complete", None),
        ],
    ));
    let final_runner = runner(store.clone(), provider.clone(), &workspace, &root, true);
    let report = final_runner
        .run_turn(
            request_for(
                &store,
                "turn:second-build",
                "submission:second-build",
                "read ledger.txt twice and report it",
            ),
            control(),
        )
        .await
        .expect("the final turn runs");
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::DeliveredUnverified
    );

    let requests = provider.requests();
    let formal: Vec<_> = requests
        .iter()
        .filter(|request| !request.tools.is_empty())
        .collect();
    assert_eq!(
        formal.len(),
        3,
        "R1, R2, and the single dispatched R3 after two builds; the summary and checkpoint asks carry no tools"
    );
    let r2 = formal[1];
    let r3 = formal[2];
    let r1_from_r2 = tool_messages(r2)[0];
    let r3_tools = tool_messages(r3);
    assert_eq!(r3_tools.len(), 2);
    assert_eq!(
        r3_tools[0], r1_from_r2,
        "the second build keeps the sent read verbatim"
    );
    assert_not_superseded(&r3_tools[0].text);
    assert_not_rewritten(&r3_tools[1].text);

    let compactions = store
        .read_all_events(SESSION, BRANCH)
        .expect("read events")
        .into_iter()
        .filter(|event| event.category == Category::ContextCompaction)
        .count();
    assert!(
        compactions >= 1,
        "the anchor had to force a fold on the second build, which is the variant under test"
    );

    let projections = context_projections(&store);
    assert_eq!(
        projections.len(),
        4,
        "one prior turn and three formal Rounds"
    );
    let p2 = &projections[2];
    let p3 = &projections[3];
    assert_eq!(
        p3["assertion"]["previousProjectionId"], p2["projection"]["projectionId"],
        "the second build must still compare against the last formal Round"
    );
    assert_eq!(p3["baselineSource"], "process");

    let _ = std::fs::remove_dir_all(&root);
}
