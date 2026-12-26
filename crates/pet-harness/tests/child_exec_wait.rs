//! A writable child task's own exec terminals: two background processes, two `wait` calls, and
//! each finished item delivered once.
//!
//! This lives in its own test binary on purpose. The steering tests arm a process-global
//! failpoint seam, and a turn started by this file would satisfy that seam and break their
//! choreography; a separate binary keeps the two processes apart.

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_harness::background_journal::read_exec_branch;
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::ports::{
    BoxFut, CapabilityState, FinishReason, ModelCapabilities, ModelLimits, Provider, ProviderError,
    ProviderOutcome, ProviderRequest, ProviderSink, Role, Usage,
};
use pet_kernel::CancelToken;
use pet_loop::TurnControl;
use pet_store::Store;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-child-exec-wait-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

// ---------------------------------------------------------------------------
// a writable child task: two background processes, two waits, each item once
// ---------------------------------------------------------------------------

struct ChildExecProvider {
    requests: Mutex<Vec<ProviderRequest>>,
    parent_calls: AtomicUsize,
    child_calls: AtomicUsize,
    quick: (String, Vec<String>),
    slow: (String, Vec<String>),
}

impl ChildExecProvider {
    fn new(quick: (String, Vec<String>), slow: (String, Vec<String>)) -> Arc<ChildExecProvider> {
        Arc::new(ChildExecProvider {
            requests: Mutex::new(Vec::new()),
            parent_calls: AtomicUsize::new(0),
            child_calls: AtomicUsize::new(0),
            quick,
            slow,
        })
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
}

const CHILD_LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

impl Provider for ChildExecProvider {
    fn provider_id(&self) -> &str {
        "test-child-exec"
    }

    fn default_model_id(&self) -> &str {
        "test-child-exec-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(CHILD_LIMITS)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            CHILD_LIMITS,
            CapabilityState::Supported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.requests
                .lock()
                .expect("requests")
                .push(request.clone());
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            let is_child = request.messages.iter().any(|message| {
                message.role == Role::System && message.text.contains("You are a child task")
            });
            if is_child {
                let call = self.child_calls.fetch_add(1, Ordering::SeqCst) + 1;
                return match call {
                    1 => scripted_tool(
                        sink,
                        "exec.start",
                        json!({"program": &self.quick.0, "args": &self.quick.1}),
                    ),
                    2 => scripted_tool(
                        sink,
                        "exec.start",
                        json!({"program": &self.slow.0, "args": &self.slow.1}),
                    ),
                    3 => scripted_tool(sink, "wait", json!({"timeoutMs": 30_000})),
                    4 => scripted_tool(sink, "exec.list", json!({})),
                    5 => scripted_tool(sink, "wait", json!({"timeoutMs": 30_000})),
                    _ => scripted_text(sink, "child done"),
                };
            }
            let call = self.parent_calls.fetch_add(1, Ordering::SeqCst) + 1;
            match call {
                1 => scripted_tool(
                    sink,
                    "task.spawn",
                    json!({
                        "task": "start two background processes and wait for each",
                        "workspaceMode": "isolated_write",
                        "budget": {"modelRequests": 10}
                    }),
                ),
                2 => scripted_tool(sink, "wait", json!({"timeoutMs": 60_000})),
                _ => scripted_text(sink, "parent done"),
            }
        })
    }
}

fn scripted_tool(
    sink: &mut dyn ProviderSink,
    name: &str,
    arguments: Value,
) -> Result<ProviderOutcome, ProviderError> {
    let draft = pet_kernel::ports::ToolCallDraft {
        call_index: 0,
        tool_name: name.to_string(),
        arguments,
    };
    sink.on_tool_call(draft.clone());
    sink.on_usage(Usage::reported(10, 5));
    Ok(ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![draft],
        attempts: 1,
    })
}

fn scripted_text(
    sink: &mut dyn ProviderSink,
    text: &str,
) -> Result<ProviderOutcome, ProviderError> {
    sink.on_text(text);
    sink.on_usage(Usage::reported(10, 5));
    Ok(ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    })
}

/// One process that outlives the request that starts the first wait, and one slow enough that
/// the first wait cannot see it finish. Both are started before the first wait, so the wait
/// blocks on a terminal fact instead of finding the quick one already delivered.
fn child_exec_programs() -> ((String, Vec<String>), (String, Vec<String>)) {
    if cfg!(windows) {
        (
            (
                "ping".to_string(),
                vec!["-n".into(), "2".into(), "127.0.0.1".into()],
            ),
            (
                "ping".to_string(),
                vec!["-n".into(), "6".into(), "127.0.0.1".into()],
            ),
        )
    } else {
        (
            ("sleep".to_string(), vec!["1".into()]),
            ("sleep".to_string(), vec!["5".into()]),
        )
    }
}

fn child_requests(requests: &[ProviderRequest]) -> Vec<&ProviderRequest> {
    requests
        .iter()
        .filter(|request| {
            request.messages.iter().any(|message| {
                message.role == Role::System && message.text.contains("You are a child task")
            })
        })
        .collect()
}

fn started_exec_ids(store: &Store) -> Vec<String> {
    store
        .read_events_of_category(Category::Branch)
        .expect("branch events")
        .into_iter()
        .filter(|event| event.payload["kind"] == json!("background_started"))
        .filter_map(|event| event.payload["taskId"].as_str().map(str::to_string))
        .collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_writable_child_accepts_exec_terminals_so_consecutive_waits_see_each_once() {
    let root = temp_root("child-exec-ack");
    let workspace = root.join("workspace");
    let (quick, slow) = child_exec_programs();
    let provider = ChildExecProvider::new(quick, slow);
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:child-exec".to_string();
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(provider.clone());
    let identity = harness.instance_identity().with_turn("turn:child-exec");
    harness
        .run_once(
            identity,
            "submission:child-exec",
            &json!({"text": "delegate two background processes to a writable child"}),
            TurnControl::headless(CancelToken::new()),
        )
        .await
        .expect("the turn runs");

    let requests = provider.requests();
    let child = child_requests(&requests);
    assert!(
        child.len() >= 5,
        "the child ran its script: {} requests",
        child.len()
    );

    let started = started_exec_ids(harness.store());
    assert_eq!(
        started.len(),
        2,
        "the child started two background processes: {started:?}"
    );

    // The last child request carries the whole history: each wait result appears once, and the
    // second wait names the other process.
    let last = child.last().expect("the last child request");
    let waited: Vec<String> = last
        .messages
        .iter()
        .filter(|message| message.role == Role::Tool)
        .filter_map(|message| {
            message
                .text
                .lines()
                .find_map(|line| line.strip_prefix("wait ended: exec "))
                .map(|rest| {
                    rest.split_whitespace()
                        .next()
                        .unwrap_or_default()
                        .to_string()
                })
        })
        .collect();
    assert_eq!(
        waited, started,
        "consecutive waits report the two terminals once each, in order"
    );

    // The direct proof of the missing ACK: both receipts were recorded as accepted.
    let branch = {
        let event = harness
            .store()
            .read_events_of_category(Category::Branch)
            .expect("branch events")
            .into_iter()
            .find(|event| event.payload["kind"] == json!("background_started"))
            .expect("a started fact exists");
        (
            event.identity.session_id.clone(),
            event.identity.branch_id.clone(),
        )
    };
    let state = read_exec_branch(harness.store(), &branch.0, &branch.1).expect("child exec lane");
    assert_eq!(state.facts.len(), 2, "two terminals: {:?}", state.facts);
    assert!(
        state.facts.iter().all(|fact| fact.accepted),
        "every exec receipt was accepted after its request was answered: {:?}",
        state
            .facts
            .iter()
            .map(|fact| (fact.task_id.clone(), fact.accepted))
            .collect::<Vec<_>>()
    );

    // Each terminal is projected to the child exactly once.
    for id in &started {
        let blocks = child
            .iter()
            .filter(|request| {
                request.messages.iter().any(|message| {
                    message.text.contains("Background processes that finished")
                        && message.text.contains(id)
                })
            })
            .count();
        assert_eq!(blocks, 1, "{id} must be projected exactly once: {blocks}");
    }

    let _ = std::fs::remove_dir_all(&root);
}
