use std::collections::VecDeque;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::ports::{
    BoxFut, ChatMessage, FinishReason, ModelLimits, Provider, ProviderError, ProviderErrorClass,
    ProviderErrorStage, ProviderOutcome, ProviderRequest, ProviderSink, Role, Usage,
};
use pet_kernel::{AcceptOutcome, Identity};
use pet_rpc::Backend;
use serde_json::{json, Value};
use tokio::sync::oneshot;

const PROFILE: &str = "profile:partial-snap";
const INSTANCE: &str = "instance:partial-snap";
const SESSION: &str = "session:partial-snap";
const BRANCH: &str = "branch:main";

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-harness-partial-snap-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("workspace dir");
    root
}

enum Step {
    PartialThenHang {
        text: String,
        reasoning: String,
        ready: oneshot::Sender<()>,
    },
    PartialThenTransportError {
        text: String,
    },
    Normal(String),
}

type SharedRequests = Arc<Mutex<Vec<Vec<ChatMessage>>>>;

struct QueueProvider {
    steps: Mutex<VecDeque<Step>>,
    requests: SharedRequests,
}

impl QueueProvider {
    fn new(steps: Vec<Step>) -> (Arc<Self>, SharedRequests) {
        let requests = Arc::new(Mutex::new(Vec::new()));
        (
            Arc::new(Self {
                steps: Mutex::new(steps.into()),
                requests: requests.clone(),
            }),
            requests,
        )
    }
}

impl Provider for QueueProvider {
    fn provider_id(&self) -> &str {
        "provider:partial-snap"
    }

    fn default_model_id(&self) -> &str {
        "model:partial-snap"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits::declared(131_072, 8_192).expect("limits"))
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: pet_kernel::CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests
            .lock()
            .expect("requests")
            .push(request.messages.clone());
        let step = self
            .steps
            .lock()
            .expect("steps")
            .pop_front()
            .expect("script covers each turn's first request");
        Box::pin(async move {
            match step {
                Step::PartialThenHang {
                    text,
                    reasoning,
                    ready,
                } => {
                    if !reasoning.is_empty() {
                        sink.on_reasoning(&reasoning);
                    }
                    sink.on_text(&text);
                    let _ = ready.send(());
                    cancel.cancelled().await;
                    Err(ProviderError::cancelled())
                }
                Step::PartialThenTransportError { text } => {
                    sink.on_text(&text);
                    Err(ProviderError::new(
                        ProviderErrorClass::Transport,
                        "loopback-free scripted transport reset after partial text",
                    )
                    .with_stage(ProviderErrorStage::Stream))
                }
                Step::Normal(text) => {
                    sink.on_text(&text);
                    sink.on_usage(Usage::reported(10, 5));
                    Ok(ProviderOutcome {
                        finish_reason: FinishReason::Stop,
                        usage: Usage::reported(10, 5),
                        text: text.clone(),
                        reasoning: String::new(),
                        tool_calls: Vec::new(),
                        attempts: 1,
                    })
                }
            }
        })
    }
}

#[derive(Default)]
struct RecordingFanout {
    display_full_texts: Mutex<Vec<String>>,
    model_message_durable_ids: Mutex<Vec<String>>,
}

impl pet_rpc::Fanout for RecordingFanout {
    fn durable(&self, event: &EventEnvelope) {
        if event.category == Category::ModelMessage {
            self.model_message_durable_ids
                .lock()
                .expect("ids")
                .push(event.event_id.clone());
        }
    }

    fn display(&self, frame: pet_rpc::DisplayFanout) {
        self.display_full_texts
            .lock()
            .expect("frames")
            .push(frame.full_text);
    }

    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}

    fn request_approval<'a>(
        &'a self,
        _request: pet_rpc::ApprovalFanoutRequest,
    ) -> BoxFut<'a, pet_rpc::ApprovalFanoutReply> {
        Box::pin(async { panic!("unexpected approval prompt under ApprovalPolicy::Allow") })
    }
}

struct Env {
    root: PathBuf,
    harness: Arc<pet_harness::Harness>,
    fanout: Arc<RecordingFanout>,
    identity: Identity,
}

impl Env {
    fn new(label: &str, provider: Arc<dyn Provider>) -> Self {
        let root = temp_root(label);
        let mut config = pet_harness::HarnessConfig::new(root.join("store"), &root);
        config.profile_id = PROFILE.into();
        config.instance_id = INSTANCE.into();
        config.instance_epoch = 1;
        let harness = Arc::new(
            pet_harness::Harness::open(config)
                .expect("open harness")
                .with_workflow(pet_harness::ApprovalPolicy::Allow)
                .with_provider(provider),
        );
        let fanout = Arc::new(RecordingFanout::default());
        harness.attach_fanout(fanout.clone());
        let identity = Identity::new(
            PROFILE,
            INSTANCE,
            1,
            "backend:local-harness",
            SESSION,
            BRANCH,
        );
        Self {
            root,
            harness,
            fanout,
            identity,
        }
    }

    fn start(&self, slug: &str) -> String {
        let submission = format!("submission:{slug}");
        let payload = json!({"text": "stream a reply for testing", "verification": null});
        let AcceptOutcome::New(receipt) = self
            .harness
            .accept(&self.identity, &submission, &payload, None)
            .expect("accept")
        else {
            panic!("new submission expected");
        };
        self.harness
            .start_turn(&self.identity, &receipt, &submission, &payload)
            .expect("start turn")
            .expect("turn id present")
    }

    async fn wait_turn_finished(&self, turn_id: &str) {
        tokio::time::timeout(Duration::from_secs(20), async {
            loop {
                let has_terminal = self
                    .harness
                    .store()
                    .read_all_events(SESSION, BRANCH)
                    .expect("events")
                    .iter()
                    .any(|e| {
                        e.category == Category::TurnTerminal
                            && e.identity.turn_id.as_deref() == Some(turn_id)
                    });
                let still_running =
                    Backend::running_turn(self.harness.as_ref(), SESSION, BRANCH).is_some();
                if has_terminal && !still_running {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap_or_else(|_| panic!("turn {turn_id} fully finished within budget"));
    }

    fn snapshot_text(&self) -> Option<String> {
        Backend::display_snapshot(self.harness.as_ref(), SESSION, BRANCH)
            .and_then(|v| v["text"].as_str().map(str::to_string))
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.harness
            .store()
            .read_all_events(SESSION, BRANCH)
            .expect("events")
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn cancel_keeps_partial_snapshot_and_persists_partial_without_duplicate_bubble() {
    let partial_text = "partial answer the user watched streaming in the panel";
    let (ready_tx, ready_rx) = oneshot::channel();
    let (provider, requests) = QueueProvider::new(vec![
        Step::PartialThenHang {
            text: partial_text.to_string(),
            reasoning: "harness partial thought".to_string(),
            ready: ready_tx,
        },
        Step::Normal("clean delivered turn two answer".to_string()),
    ]);
    let env = Env::new("harness-cancel-snap", provider);
    let turn1 = env.start("snap-t1");
    tokio::time::timeout(Duration::from_secs(5), ready_rx)
        .await
        .expect("partial chunks emitted")
        .expect("ready sender not dropped");
    assert_eq!(
        env.snapshot_text().as_deref(),
        Some(partial_text),
        "precondition: non-empty partial last_text was already visible in displaySnapshot"
    );

    Backend::cancel(
        env.harness.as_ref(),
        &env.identity,
        Some(&turn1),
        "user_stop",
    )
    .expect("cancel RPC accepted");
    env.wait_turn_finished(&turn1).await;

    assert_eq!(
        env.snapshot_text().as_deref(),
        Some(partial_text),
        "cancel settlement must not wipe non-empty partial snapshot with empty report.answer"
    );
    let events = env.events();
    assert_eq!(
        events
            .iter()
            .filter(|e| e.category == Category::TurnTerminal
                && e.identity.turn_id.as_deref() == Some(&turn1))
            .count(),
        1
    );
    let t1_terminal = events
        .iter()
        .find(|e| {
            e.category == Category::TurnTerminal && e.identity.turn_id.as_deref() == Some(&turn1)
        })
        .expect("turn 1 terminal");
    assert_eq!(t1_terminal.payload["terminalState"], json!("cancelled"));
    assert_eq!(
        events
            .iter()
            .filter(|e| e.category == Category::Delivery
                && e.identity.turn_id.as_deref() == Some(&turn1))
            .count(),
        0,
        "cancelled turn still produces no Delivery record"
    );
    assert_eq!(
        events
            .iter()
            .filter(|e| e.category == Category::ToolCall
                && e.identity.turn_id.as_deref() == Some(&turn1))
            .count(),
        0
    );
    let t1_partials: Vec<Value> = events
        .iter()
        .filter(|e| {
            e.category == Category::ModelMessage && e.identity.turn_id.as_deref() == Some(&turn1)
        })
        .map(|e| e.payload.clone())
        .collect();
    assert_eq!(
        t1_partials.len(),
        1,
        "one partial model_message on cancel: {t1_partials:?}"
    );
    assert_eq!(t1_partials[0]["finishReason"], json!("cancelled"));
    let partial_request_id = t1_partials[0]["requestId"]
        .as_str()
        .expect("requestId")
        .to_string();

    let turn2 = env.start("snap-t2");
    env.wait_turn_finished(&turn2).await;
    assert_eq!(
        env.snapshot_text().as_deref(),
        Some("clean delivered turn two answer"),
        "normal delivery still updates displaySnapshot"
    );
    let all_requests = requests.lock().expect("requests");
    // Turn 2's first model request is the second recorded request on the wire.
    let turn2_messages = all_requests
        .get(1)
        .expect("turn 2 made a model request")
        .clone();
    drop(all_requests);
    assert_eq!(
        turn2_messages
            .iter()
            .filter(|m| m.role == Role::Assistant && m.text.contains(partial_text))
            .count(),
        1,
        "full Harness next turn context carries the persisted partial once"
    );
    assert_eq!(
        env.events()
            .iter()
            .filter(|e| e.category == Category::ModelMessage
                && e.payload["requestId"] == partial_request_id)
            .count(),
        1,
        "cold/replay store log has one ModelMessage for that requestId"
    );
    assert_eq!(
        env.fanout
            .model_message_durable_ids
            .lock()
            .expect("ids")
            .len(),
        2,
        "one durable model_message fanout per model message (no extra display frame)"
    );
    env.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn transport_error_keeps_failed_terminal_snapshot_and_partial_history() {
    let partial_text = "partial sentence before socket reset";
    let (provider, requests) = QueueProvider::new(vec![
        Step::PartialThenTransportError {
            text: partial_text.to_string(),
        },
        Step::Normal("clean answer after error turn".to_string()),
    ]);
    let env = Env::new("harness-error-snap", provider);
    let turn1 = env.start("err-t1");
    env.wait_turn_finished(&turn1).await;

    assert_eq!(
        env.snapshot_text().as_deref(),
        Some(partial_text),
        "failed settlement must not wipe partial displaySnapshot with empty report.answer"
    );
    let events = env.events();
    let t1_terminal = events
        .iter()
        .find(|e| {
            e.category == Category::TurnTerminal && e.identity.turn_id.as_deref() == Some(&turn1)
        })
        .expect("turn 1 terminal");
    assert_eq!(t1_terminal.payload["terminalState"], json!("failed"));
    assert!(
        t1_terminal.payload["reasonCodes"]
            .as_array()
            .expect("reasonCodes")
            .iter()
            .any(|code| code["code"] == "provider_error"),
        "original provider_error reason preserved: {}",
        t1_terminal.payload["reasonCodes"]
    );
    assert_eq!(
        events
            .iter()
            .filter(|e| e.category == Category::Delivery
                && e.identity.turn_id.as_deref() == Some(&turn1))
            .count(),
        0
    );
    let t1_partials: Vec<Value> = events
        .iter()
        .filter(|e| {
            e.category == Category::ModelMessage && e.identity.turn_id.as_deref() == Some(&turn1)
        })
        .map(|e| e.payload.clone())
        .collect();
    assert_eq!(t1_partials.len(), 1);
    assert_eq!(t1_partials[0]["finishReason"], json!("error"));

    let turn2 = env.start("err-t2");
    env.wait_turn_finished(&turn2).await;
    assert_eq!(
        env.snapshot_text().as_deref(),
        Some("clean answer after error turn")
    );
    let turn2_messages = requests
        .lock()
        .expect("requests")
        .get(1)
        .cloned()
        .expect("turn 2 request");
    assert_eq!(
        turn2_messages
            .iter()
            .filter(|m| m.role == Role::Assistant && m.text.contains(partial_text))
            .count(),
        1
    );
    env.cleanup();
}

struct RewriteAnswerHook {
    rewritten: String,
}

impl pet_loop::LoopHook for RewriteAnswerHook {
    fn id(&self) -> &str {
        "test-rewrite-answer-for-snapshot"
    }

    fn points(&self) -> &'static [pet_loop::HookPoint] {
        static POINTS: [pet_loop::HookPoint; 1] = [pet_loop::HookPoint::StepStopping];
        &POINTS
    }

    fn handle<'a>(
        &'a self,
        _context: &'a pet_loop::HookContext,
        _payload: &'a pet_loop::HookPayload,
    ) -> pet_loop::hooks::HookFuture<'a> {
        let rewritten = self.rewritten.clone();
        Box::pin(async move {
            Ok(pet_loop::HookDecision::Rewrite(pet_loop::HookPayload {
                text: Some(rewritten),
                directive: None,
                calls: None,
            }))
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn normal_delivery_display_snapshot_updates_to_final_report_answer() {
    let (provider, _requests) = QueueProvider::new(vec![Step::Normal(
        "streamed before hook rewrite".to_string(),
    )]);
    let env = Env::new("harness-answer-snap-update", provider);
    env.harness
        .hooks()
        .register(
            SESSION,
            Arc::new(RewriteAnswerHook {
                rewritten: "hook rewritten delivery answer".to_string(),
            }),
        )
        .expect("hook registration");

    let turn = env.start("snap-update");
    env.wait_turn_finished(&turn).await;
    let events = env.events();
    let terminal = events
        .iter()
        .find(|e| {
            e.category == Category::TurnTerminal && e.identity.turn_id.as_deref() == Some(&turn)
        })
        .expect("terminal");
    assert_ne!(terminal.payload["terminalState"], json!("failed"));
    assert_eq!(
        env.snapshot_text().as_deref(),
        Some("hook rewritten delivery answer"),
        "normal delivery must update displaySnapshot to final report.answer even when a hook rewrote the streamed draft"
    );
    env.cleanup();
}
