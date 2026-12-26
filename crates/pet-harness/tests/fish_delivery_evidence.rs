//! End-to-end test of the automatic reviewer receiving host-run independent delivery
//! probe evidence through a real `Harness` turn. Uses a real Chromium probe and a
//! scripted text-only model provider (no visual model calls).

use std::collections::VecDeque;
use std::path::Path;
use std::sync::{Arc, Mutex};

use pet_harness::config_service::ConfigService;
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::{Category, FinishReason, TerminalState};
use pet_kernel::ports::{
    BoxFut, CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
    ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::CancelToken;
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use serde_json::{json, Value};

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

struct RoutedProvider {
    limits: ModelLimits,
    capabilities: ModelCapabilities,
    parent: Mutex<VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
}

impl RoutedProvider {
    fn new(parent: Vec<ProviderOutcome>) -> Self {
        let limits = ModelLimits::declared(131_072, 4_096).unwrap();
        Self {
            limits,
            capabilities: ModelCapabilities::declared(
                limits,
                CapabilityState::Unsupported,
                CapabilityState::Supported,
                CapabilityState::Unknown,
            ),
            parent: Mutex::new(parent.into()),
            requests: Mutex::new(Vec::new()),
        }
    }

    fn reviewer_request(&self) -> Option<String> {
        self.requests.lock().unwrap().iter().find_map(|req| {
            let text = req
                .messages
                .iter()
                .map(|m| m.text.as_str())
                .collect::<Vec<_>>()
                .join("\n");
            text.contains("独立挑刺").then_some(text)
        })
    }
}

impl Provider for RoutedProvider {
    fn provider_id(&self) -> &str {
        "provider:fish-delivery-evidence"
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
        let review = request.messages.iter().any(|m| m.text.contains("独立挑刺"));
        self.requests.lock().unwrap().push(request);
        Box::pin(async move {
            let outcome = if review {
                // Reviewer disobeys the brief and tries to give a clean no_gap on author
                // previews alone; the loop gate must not let probe fail be masked.
                ProviderOutcome {
                    finish_reason: FinishReason::Stop,
                    usage: Usage::reported(10, 5),
                    text: r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#
                        .to_string(),
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                }
            } else {
                self.parent
                    .lock()
                    .unwrap()
                    .pop_front()
                    .unwrap_or_else(|| ProviderOutcome {
                        finish_reason: FinishReason::Stop,
                        usage: Usage::reported(10, 5),
                        text: "final draft".to_string(),
                        reasoning: String::new(),
                        tool_calls: Vec::new(),
                        attempts: 1,
                    })
            };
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

fn tool_write(path: &Path, content: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.write".to_string(),
            arguments: json!({"path": pet_kernel::paths::display_path(path), "content": content}),
        }],
        attempts: 1,
    }
}

fn text_stop(text: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

fn note_texts(harness: &Harness) -> Vec<String> {
    let identity = harness.instance_identity();
    harness
        .store()
        .read_all_events(&identity.session_id, &identity.branch_id)
        .unwrap()
        .into_iter()
        .filter(|e| e.category == Category::UserIntent)
        .filter_map(|e| {
            harness
                .store()
                .get_blob(e.payload["contentRef"]["digest"].as_str()?)
                .ok()
        })
        .map(|b| String::from_utf8_lossy(&b).into_owned())
        .collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn real_auto_reviewer_runs_host_probe_and_gate_blocks_no_gap_on_probe_fail() {
    let root = std::env::temp_dir().join(format!(
        "fish-delivery-evidence-e2e-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let index = workspace.join("index.html");
    let html = r#"<!doctype html><html><body>
<img id="ref" src="missing-ref.png" width="60" height="60">
<canvas id="c" width="300" height="200" style="width:300px;height:200px"></canvas>
<script>

const ctx = document.getElementById('c').getContext('2d');
function draw(t) { ctx.fillStyle = '#222'; ctx.fillRect(0,0,300,200); ctx.fillStyle='#eee'; ctx.fillRect((t/10)%250,10,20,20); requestAnimationFrame(draw); }
requestAnimationFrame(draw);
</script></body></html>"#;
    std::fs::write(&index, html).unwrap();

    let provider = Arc::new(RoutedProvider::new(vec![
        tool_write(&index, &format!("{html}<!-- edited -->")),
        text_stop("draft ready"),
        text_stop("final answer"),
    ]));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 2;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    config.loop_config.budget.max_model_requests = Some(32);
    let harness = Arc::new(
        Harness::open(config)
            .unwrap()
            .with_provider(provider.clone()),
    );
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool": {"enabled": true}}),
            fingerprint: json!({"test": "fish-delivery-evidence"}),
            mutation_id: "mutation:fish-delivery-evidence".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();

    seed_model_delegation_row(harness.store(), "turn:fish-delivery-e2e");
    let report = tokio::time::timeout(
        std::time::Duration::from_secs(240),
        harness.run_once(
            harness
                .instance_identity()
                .with_turn("turn:fish-delivery-e2e"),
            "submission:fish-delivery-e2e",
            &json!({"text": "deliver the interactive canvas page"}),
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        ),
    )
    .await
    .expect("turn completes within timeout")
    .expect("turn runs");

    let review_text = provider
        .reviewer_request()
        .expect("reviewer child was spawned");
    assert!(
        review_text.contains("independentDeliveryEvidence"),
        "reviewer brief carries independent evidence"
    );
    assert!(
        review_text.contains("producerEvidence"),
        "reviewer brief separates producer evidence"
    );
    assert!(
        review_text.contains("image_decode"),
        "reviewer brief shows image_decode check result"
    );

    let evidence_root = workspace.join(".dsh-delivery-evidence");
    let mut found_result: Option<Value> = None;
    for entry in std::fs::read_dir(&evidence_root)
        .expect("evidence root exists")
        .flatten()
    {
        let candidate = entry.path().join("deliverable/result.json");
        if candidate.is_file() {
            found_result = serde_json::from_str(&std::fs::read_to_string(candidate).unwrap()).ok();
        }
    }
    let result = found_result.expect("host probe wrote result.json under evidence root");
    let image_check = result["checks"]
        .as_array()
        .unwrap()
        .iter()
        .find(|c| c["id"] == "image_decode")
        .unwrap();
    assert_eq!(
        image_check["status"], "fail",
        "host probe caught broken image on clean copy"
    );
    let cold_check = result["checks"]
        .as_array()
        .unwrap()
        .iter()
        .find(|c| c["id"] == "cold_start")
        .expect("cold_start check present");
    assert_eq!(
        cold_check["status"], "pass",
        "healthy canvas fixture paints within budget: {cold_check}"
    );
    let cold_summary = cold_check["summary"].as_str().unwrap().to_string();
    assert!(cold_summary.chars().any(|c| c.is_ascii_digit()) && cold_summary.contains("ms"));
    assert!(
        review_text.contains(&cold_summary),
        "reviewer brief receives numeric cold_start check summary: {cold_summary}"
    );
    assert!(
        review_text.contains("\"checks\""),
        "reviewer brief carries checks array"
    );

    assert_eq!(report.answer, "draft ready");
    let parent_requests = provider
        .requests
        .lock()
        .unwrap()
        .iter()
        .filter(|req| {
            !req.messages
                .iter()
                .any(|message| message.text.contains("独立挑刺"))
        })
        .count();
    assert_eq!(
        parent_requests, 2,
        "probe mechanical U/N items open no parent adjudication round: {parent_requests}"
    );
    let notes = note_texts(&harness);
    assert!(
        !notes.iter().any(|n| n.contains("Reviewer report:")),
        "U/N-only report after gate Proceeds without a parent fish-review note: {notes:?}"
    );
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);

    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}
