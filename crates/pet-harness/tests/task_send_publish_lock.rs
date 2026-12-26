//! `task.send` and a real child runner's durable display must not invert locks.
//!
//! The child loop holds the child branch publication gate across append→publish and calls the
//! real `ChildDisplay`, which reports progress through the task service. A parent send must
//! serialise with settlement without holding the task-state lock across the child's branch
//! publication gate. Two barriers fix the order: the child holds the branch gate after append,
//! then the parent has passed its admission check.

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc;
use std::sync::Arc;
use std::time::{Duration, Instant};

use pet_harness::tasks::{ParentScope, SpawnRequest, TaskBudget, WorkspaceMode};
use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::failpoint;
use pet_kernel::ports::{
    BoxFut, CapabilityState, FinishReason, ModelCapabilities, ModelLimits, Provider, ProviderError,
    ProviderOutcome, ProviderRequest, ProviderSink, Role, Usage,
};
use pet_kernel::{CancelToken, Identity};
use pet_tools::tasks::TaskSendCall;

const LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

struct BlockingChildProvider {
    entered: Arc<tokio::sync::Semaphore>,
    release: Arc<tokio::sync::Semaphore>,
    child_calls: AtomicUsize,
}

fn text_turn(sink: &mut dyn ProviderSink, text: &str) -> Result<ProviderOutcome, ProviderError> {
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

impl Provider for BlockingChildProvider {
    fn provider_id(&self) -> &str {
        "test-send-lock"
    }

    fn default_model_id(&self) -> &str {
        "test-send-lock-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(LIMITS)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            LIMITS,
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
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            let is_child = request.messages.iter().any(|message| {
                message.role == Role::System && message.text.contains("You are a child task")
            });
            if is_child {
                let call = self.child_calls.fetch_add(1, Ordering::SeqCst) + 1;
                if call == 1 {
                    self.entered.add_permits(1);
                    let permit = self
                        .release
                        .acquire()
                        .await
                        .map_err(|_| ProviderError::cancelled())?;
                    permit.forget();
                    return text_turn(sink, "child answer");
                }
                return text_turn(sink, "child done");
            }
            text_turn(sink, "parent answer")
        })
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-send-lock-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

async fn wait_until(mut done: impl FnMut() -> bool, label: &str) {
    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline {
        if done() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("timed out waiting for {label}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn parent_send_and_real_child_display_progress_do_not_deadlock() {
    let root = temp_root("abba");
    let workspace = root.join("workspace");
    let provider = Arc::new(BlockingChildProvider {
        entered: Arc::new(tokio::sync::Semaphore::new(0)),
        release: Arc::new(tokio::sync::Semaphore::new(0)),
        child_calls: AtomicUsize::new(0),
    });
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:send-lock".to_string();
    config.loop_config.provider_id = "test-send-lock".to_string();
    config.loop_config.model_id = "test-send-lock-model".to_string();
    config.loop_config.budget.max_model_requests = Some(20);
    config.loop_config.budget.max_wall_clock_ms = 60_000;
    config.loop_config.wall_clock_explicit = true;
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_provider(provider.clone());
    let base = harness.instance_identity();
    let parent = Identity::new(
        &base.profile_id,
        &base.instance_id,
        base.instance_epoch,
        "backend:local-harness",
        "session:send-lock",
        "branch:main",
    )
    .with_turn("turn:parent");
    harness
        .store()
        .record_turn_start(&parent, "turn:parent", None)
        .expect("parent turn recorded");
    harness
        .tasks()
        .begin_turn("turn:parent", &workspace, Some(16))
        .expect("parent task state");
    let scope = ParentScope::turn("turn:parent", &parent.session_id, &workspace, 16);
    let receipt = harness
        .tasks()
        .spawn(
            &scope,
            SpawnRequest {
                task: "emit a durable model step".to_string(),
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
        .expect("child spawns");
    let task_id = receipt.task_id.clone();

    let entered = provider
        .entered
        .acquire()
        .await
        .expect("the child reached its provider");
    entered.forget();

    let child_seam = failpoint::arm(failpoint::EMIT_AFTER_APPEND);
    let send_seam = failpoint::arm("tasks.send.after_admission_check");
    provider.release.add_permits(1);
    assert!(
        child_seam.wait_hit(Duration::from_secs(10)),
        "the child stopped after appending while holding its branch publication gate"
    );

    let tasks = harness.tasks();
    let call = TaskSendCall {
        parent_turn_id: "turn:parent".to_string(),
        identity: parent.clone(),
        task_id: task_id.clone(),
        message: "focus on the parser before answering".to_string(),
        run_generation: Some(1),
        operation_id: Some("op:send-lock".to_string()),
    };
    let (send_tx, send_rx) = mpsc::channel();
    let send_thread = std::thread::spawn(move || {
        let result = tasks.send_guidance(&call);
        let _ = send_tx.send(result);
    });
    assert!(
        send_seam.wait_hit(Duration::from_secs(10)),
        "the parent send stopped after its state/generation admission check"
    );

    child_seam.release();
    send_seam.release();

    let reply = send_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("the parent send finishes instead of deadlocking")
        .expect("guidance is accepted");
    assert_eq!(reply.task_id, task_id);
    assert_eq!(reply.run_generation, 1);

    let service = harness.tasks();
    wait_until(
        || {
            service
                .child(&task_id)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "the child finishes its turn and settles",
    )
    .await;
    send_thread.join().expect("send thread joins");

    let guidance_events: Vec<_> = harness
        .store()
        .read_events_of_category(Category::Branch)
        .expect("branch events")
        .into_iter()
        .filter(|event| {
            event.payload.get("kind").and_then(|value| value.as_str()) == Some("task_guidance")
                && event.payload.get("taskId").and_then(|value| value.as_str())
                    == Some(task_id.as_str())
        })
        .collect();
    assert_eq!(
        guidance_events.len(),
        1,
        "the guidance is written exactly once"
    );
    let child = service.child(&task_id).expect("the child slot is readable");
    assert_eq!(
        child.result.map(|result| result.summary),
        Some("child done".to_string()),
        "the child completed its own turn after carrying the guidance"
    );
    let _ = std::fs::remove_dir_all(&root);
}
