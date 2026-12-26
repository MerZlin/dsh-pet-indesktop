//! Delivery evidence gate tests on the real loop seam (`TurnRunner` + store).
//! Mock ports stand in for the host-side probe runner by filling
//! `FishReviewRequest::delivery_evidence_slot`; no model or browser is called.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, FinishReason};
use pet_kernel::ports::{
    BoxFut, CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
    ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, FishReviewPort, FishReviewRequest, LoopConfig, ProcessVerifier,
    ScriptedBroker, SharedSteering, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

const PROFILE: &str = "profile:delivery-gate";
const INSTANCE: &str = "instance:delivery-gate";
const SESSION: &str = "session:delivery-gate";
const BRANCH: &str = "branch:delivery-gate";

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-delivery-gate-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

struct Scripted {
    limits: ModelLimits,
    turns: Mutex<VecDeque<ProviderOutcome>>,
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

    fn request_count(&self) -> usize {
        self.requests.lock().expect("requests").len()
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        "provider:delivery-gate"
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
) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls,
        attempts: 1,
    }
}

fn text(answer: &str) -> ProviderOutcome {
    outcome(FinishReason::Stop, answer, Vec::new())
}

fn write_call(path: &Path, content: &str) -> ProviderOutcome {
    outcome(
        FinishReason::ToolUse,
        "",
        vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.write".to_string(),
            arguments: json!({"path": display(path), "content": content}),
        }],
    )
}

#[derive(Debug)]
struct MockDeliveryPort {
    steps: Mutex<VecDeque<(Option<Value>, String)>>,
}

impl MockDeliveryPort {
    fn new(steps: Vec<(Option<Value>, String)>) -> Self {
        MockDeliveryPort {
            steps: Mutex::new(steps.into()),
        }
    }
}

impl FishReviewPort for MockDeliveryPort {
    fn review(&self, request: FishReviewRequest) -> BoxFut<'_, Result<Option<String>, String>> {
        let (evidence, output) = self
            .steps
            .lock()
            .unwrap()
            .pop_front()
            .expect("mock review step available");
        if let Some(value) = evidence {
            *request.delivery_evidence_slot.lock().unwrap() = Some(value);
        }
        Box::pin(async move { Ok(Some(output)) })
    }
}

fn evidence_json(workspace: &Path, mechanical_status: &str) -> Value {
    let browser_ok = mechanical_status != "unverified";
    json!({
        "schema": "delivery-probe-evidence/1",
        "origin": "independent_isolated_probe",
        "applies": true,
        "mechanicalStatus": mechanical_status,
        "browserEvidenceAvailable": browser_ok,
        "probeVerdict": if mechanical_status == "fail" { "fail" } else { "unverified" },
        "qualityVerdict": "unverified",
        "deliverable": display(workspace),
        "entryRel": "index.html",
        "treeMatchesCurrent": browser_ok,
        "copyVerified": browser_ok,
        "checks": [
            {"id": "motion_evidence", "status": if browser_ok { "pass" } else { "unverified" }, "severity": "risk", "summary": "motion"},
            {"id": "quality_verdict", "status": "unverified", "severity": "major", "summary": "quality unverified"}
        ],
        "failedChecks": if mechanical_status == "fail" {
            json!([{"id": "image_decode", "status": "fail", "severity": "major", "summary": "1 broken image(s) of 1 naturalWidth=0"}])
        } else { json!([]) },
        "blockingFailures": if mechanical_status == "fail" {
            json!([{"id": "image_decode", "status": "fail", "severity": "major", "summary": "1 broken image(s) of 1 naturalWidth=0"}])
        } else { json!([]) },
        "unverifiedCheckIds": if browser_ok { json!(["quality_verdict"]) } else { json!([]) },
        "reasonCode": if browser_ok { Value::Null } else { json!("playwright_missing") },
        "reason": if browser_ok { Value::Null } else { json!("playwright is not installed") },
        "rerunCommand": {
            "program": "pet-harness",
            "args": ["verify-delivery", "--deliverable", display(workspace)]
        }
    })
}

fn review_runner(
    store: Store,
    provider: Arc<Scripted>,
    port: Arc<dyn FishReviewPort>,
    workspace: &Path,
    root: &Path,
) -> TurnRunner {
    let policy = PolicyConfig::for_workspace(&display(workspace), 1)
        .journal_root(&display(&root.join("store")));
    TurnRunner::new(
        store,
        provider,
        pet_tools::registry(workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:delivery-gate".to_string(),
            model_id: "model:delivery-gate".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            fish_school_enabled: true,
            fish_review: Some(port),
            environment_tail: false,
            turn_checkpoints: false,
            ..LoopConfig::default()
        },
    )
}

fn seed_model_delegation(store: &pet_store::Store, turn_id: &str) {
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

fn request_for(store: &Store, turn_id: &str, submission_id: &str) -> TurnRequest {
    seed_model_delegation(store, turn_id);
    let payload = json!({"text": "deliver the interactive page"});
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
        AcceptOutcome::Conflict { .. } => panic!("fresh submission"),
    };
    TurnRequest {
        identity,
        submission_id: submission_id.to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "deliver the interactive page".to_string(),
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

fn review_notes(store: &Store) -> Vec<String> {
    store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .filter(|event| event.category == Category::UserIntent)
        .filter_map(|event| {
            event.payload["contentRef"]["digest"]
                .as_str()
                .map(str::to_string)
        })
        .filter_map(|digest| store.get_blob(&digest).ok())
        .map(|bytes| String::from_utf8_lossy(&bytes).to_string())
        .filter(|text| text.contains("Reviewer report:"))
        .collect()
}

fn machine_notes(store: &Store, subtype: &str) -> Vec<String> {
    store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .filter(|event| {
            event.category == Category::UserIntent
                && event.payload["applicationSource"]["machine"]["subtype"] == subtype
        })
        .filter_map(|event| {
            event.payload["contentRef"]["digest"]
                .as_str()
                .map(str::to_string)
        })
        .filter_map(|digest| store.get_blob(&digest).ok())
        .map(|bytes| String::from_utf8_lossy(&bytes).to_string())
        .collect()
}

#[tokio::test(flavor = "multi_thread")]
async fn author_previews_only_no_gap_becomes_unverified_with_three_unchecked() {
    let root = temp_root("previews-only");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("index.html");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "<img src='missing.png'>"),
            text("draft"),
            text("UNEXPECTED_ADJUDICATION_ROUND"),
        ],
    ));
    let port = Arc::new(MockDeliveryPort::new(vec![(
        Some(evidence_json(&workspace, "unverified")),
        r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#.to_string(),
    )]));
    let runner = review_runner(store.clone(), provider.clone(), port, &workspace, &root);
    let report = runner
        .run_turn(
            request_for(&store, "turn:gate-previews", "submission:gate-previews"),
            control(),
        )
        .await
        .unwrap();

    assert_eq!(
        provider.request_count(),
        2,
        "gate-generated unchecked/nextCheck must not open an adjudication request"
    );
    assert_eq!(report.answer, "draft");
    assert!(
        !provider
            .requests
            .lock()
            .unwrap()
            .iter()
            .any(|request| request.messages.iter().any(|message| message
                .text
                .contains("Automatic reviewer findings awaiting per-finding adjudication"))),
        "no request may ask for U/N adjudication"
    );
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::DeliveredUnverified,
        "unverified delivery must stay delivered_unverified without claiming clean"
    );
    let notes = review_notes(&store);
    assert!(
        notes.is_empty(),
        "U/N-only report after delivery evidence gate Proceeds without a fish-review note: {notes:?}"
    );
    assert!(machine_notes(&store, "review-adjudication").is_empty());

    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn probe_fail_with_reviewer_no_gap_still_surfaces_failures_without_claiming_clean() {
    let root = temp_root("probe-fail-no-gap");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("index.html");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "<img src='missing.png'>"),
            text("draft"),
            text("UNEXPECTED_ADJUDICATION_ROUND"),
        ],
    ));
    let port = Arc::new(MockDeliveryPort::new(vec![(
        Some(evidence_json(&workspace, "fail")),
        r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#.to_string(),
    )]));
    let runner = review_runner(store.clone(), provider.clone(), port, &workspace, &root);
    let report = runner
        .run_turn(
            request_for(&store, "turn:gate-fail-nogap", "submission:gate-fail-nogap"),
            control(),
        )
        .await
        .unwrap();

    assert_eq!(
        provider.request_count(),
        2,
        "probe-fail mechanical unchecked items are recorded in the note, not adjudicated in a model round"
    );
    assert_ne!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Failed
    );
    let notes = review_notes(&store);
    assert!(
        notes.is_empty(),
        "probe-fail mechanical U/N-only report writes no duplicate fish-review note: {notes:?}"
    );
    assert!(machine_notes(&store, "review-adjudication").is_empty());

    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn no_gap_with_only_reviewer_unchecked_and_next_check_opens_no_adjudication_round() {
    let root = temp_root("reviewer-unchecked-only");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("index.html");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "<canvas id='c'></canvas>"),
            text("draft"),
            text("UNEXPECTED_ADJUDICATION_ROUND"),
        ],
    ));
    let port = Arc::new(MockDeliveryPort::new(vec![(
        Some(evidence_json(&workspace, "no_blocker_fail")),
        r#"{"verdict":"no_gap","findings":[],"unchecked":["用户截图仍未独立核对"],"nextCheck":["人工在真机浏览器打开核对"]}"#.to_string(),
    )]));
    let runner = review_runner(store.clone(), provider.clone(), port, &workspace, &root);
    let report = runner
        .run_turn(
            request_for(&store, "turn:gate-u-n-only", "submission:gate-u-n-only"),
            control(),
        )
        .await
        .unwrap();

    assert_eq!(
        provider.request_count(),
        2,
        "no_gap + 0 findings + reviewer U/N must cost zero extra parent model requests"
    );
    assert_eq!(report.answer, "draft");
    let notes = review_notes(&store);
    assert!(
        notes.is_empty(),
        "no_gap with only reviewer U/N writes no fish-review note: {notes:?}"
    );
    assert!(machine_notes(&store, "review-adjudication").is_empty());
    assert!(machine_notes(&store, "review-adjudication-unconfirmed").is_empty());

    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn probe_fail_observed_finding_drives_rework_while_suggestion_does_not() {
    let root = temp_root("probe-fail-rework");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("index.html");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "<img src='missing.png'>"),
            text("draft v1"),
            text(
                r#"{"status":"continue","reason":"fix broken image","next_step":"fix image","source":"review","findingIds":["F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"probe image_decode fail naturalWidth=0"},{"findingId":"F2","decision":"out_of_scope","reason":"optional suggestion"}]}"#,
            ),
            write_call(&target, "<img src='ok.png'>"),
            text("draft v2"),
        ],
    ));
    let reviewer_first = r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"参考图缺失破图","evidence":"independentDeliveryEvidence image_decode fail naturalWidth=0 result.json","nextCheck":"运行探针复核 image_decode"},{"id":"F2","kind":"suggestion","claim":"可选配色微调","evidence":"审美偏好","nextCheck":"可选调整"}],"unchecked":["曲柄方向"],"nextCheck":[]}"#;
    let port = Arc::new(MockDeliveryPort::new(vec![
        (
            Some(evidence_json(&workspace, "fail")),
            reviewer_first.to_string(),
        ),
        (
            Some(evidence_json(&workspace, "no_blocker_fail")),
            r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#.to_string(),
        ),
    ]));
    let runner = review_runner(store.clone(), provider.clone(), port, &workspace, &root);
    let report = runner
        .run_turn(
            request_for(&store, "turn:gate-rework", "submission:gate-rework"),
            control(),
        )
        .await
        .unwrap();

    assert_eq!(
        std::fs::read_to_string(&target).unwrap(),
        "<img src='ok.png'>",
        "probe-backed observed F1 must drive rework"
    );
    assert_eq!(report.answer, "draft v2");
    let notes = review_notes(&store);
    assert_eq!(
        notes.len(),
        1,
        "the findings review writes its note and the clean post-rework review writes none: {notes:?}"
    );
    assert!(
        notes[0].contains("\"kind\":\"suggestion\""),
        "suggestion kind preserved: {}",
        notes[0]
    );
    assert!(
        notes[0].contains("曲柄方向"),
        "reviewer unchecked text stays complete in the note even when F findings are adjudicated: {}",
        notes[0]
    );
    assert!(
        !notes[0].contains("\"verdict\":\"no_gap\""),
        "the surviving note belongs to the first findings review, not a clean no_gap report: {}",
        notes[0]
    );

    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn port_without_delivery_evidence_keeps_existing_review_behavior() {
    let root = temp_root("legacy-port");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![write_call(&target, "hello"), text("draft")],
    ));
    let port = Arc::new(MockDeliveryPort::new(vec![(
        None,
        r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#.to_string(),
    )]));
    let runner = review_runner(store.clone(), provider.clone(), port, &workspace, &root);
    runner
        .run_turn(
            request_for(&store, "turn:gate-legacy", "submission:gate-legacy"),
            control(),
        )
        .await
        .unwrap();

    let notes = review_notes(&store);
    assert!(
        notes.is_empty(),
        "clean no_gap report with a legacy port writes no fish-review note: {notes:?}"
    );

    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[derive(Debug)]
struct SlotWriterThenHang {
    evidence: Value,
    cancel_seen_on_drop: Arc<std::sync::atomic::AtomicBool>,
    entered: Arc<tokio::sync::Notify>,
}

struct DropProbe {
    cancel: pet_kernel::CancelToken,
    seen: Arc<std::sync::atomic::AtomicBool>,
}

impl Drop for DropProbe {
    fn drop(&mut self) {
        self.seen.store(
            self.cancel.is_cancelled(),
            std::sync::atomic::Ordering::SeqCst,
        );
    }
}

impl FishReviewPort for SlotWriterThenHang {
    fn review(&self, request: FishReviewRequest) -> BoxFut<'_, Result<Option<String>, String>> {
        *request.delivery_evidence_slot.lock().unwrap() = Some(self.evidence.clone());
        self.entered.notify_one();
        let guard = DropProbe {
            cancel: request.cancel.clone(),
            seen: self.cancel_seen_on_drop.clone(),
        };
        Box::pin(async move {
            let _guard = guard;
            std::future::pending::<Result<Option<String>, String>>().await
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn turn_cancel_reaches_review_request_token_and_leaves_no_stale_review_note() {
    use std::sync::atomic::{AtomicBool, Ordering};

    let root = temp_root("cancel-token");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("index.html");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![write_call(&target, "<img src='x.png'>"), text("draft")],
    ));
    let seen = Arc::new(AtomicBool::new(false));
    let entered = Arc::new(tokio::sync::Notify::new());
    let port = Arc::new(SlotWriterThenHang {
        evidence: evidence_json(&workspace, "no_blocker_fail"),
        cancel_seen_on_drop: seen.clone(),
        entered: entered.clone(),
    });
    let runner = review_runner(store.clone(), provider, port, &workspace, &root);

    let turn_cancel = pet_kernel::CancelToken::new();
    let canceller = turn_cancel.clone();
    tokio::spawn(async move {
        tokio::time::timeout(std::time::Duration::from_secs(5), entered.notified())
            .await
            .expect("review starts before the cancellation probe");
        canceller.cancel("user pressed stop", "2026-12-23T16:02:00+08:00");
    });

    let mut turn_control = control();
    turn_control.cancel = turn_cancel;
    let report = tokio::time::timeout(
        std::time::Duration::from_secs(10),
        runner.run_turn(
            request_for(
                &store,
                "turn:gate-cancel-token",
                "submission:gate-cancel-token",
            ),
            turn_control,
        ),
    )
    .await
    .expect("turn returns after cancel")
    .unwrap();

    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Cancelled
    );
    assert!(
        seen.load(Ordering::SeqCst),
        "FishReviewRequest.cancel must be cancelled when turn.cancel fires, so a blocking host probe can see it"
    );
    assert!(
        review_notes(&store).is_empty(),
        "cancelled review must not persist a clean/no_gap note"
    );

    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}
