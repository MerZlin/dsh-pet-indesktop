//! The independent evaluator (Astra kernel plan §3): another context, three answers, one
//! subject.
//!
//! What these tests hold:
//!
//! 1. insufficient evidence is `unknown` — not `pass`, not `fail` — including the case where
//!    the model answered `pass` over a deliverable it was never shown;
//! 2. a verdict is bound to the revision and tree it judged: a new revision gets no answer from
//!    the old one, and the recorded event cannot be read back for it;
//! 3. the evaluator's request carries none of the producing conversation — one message, no
//!    tools, and a canary written into the producer's own message does not reach it;
//! 4. a failed or cancelled evaluation closes as `unknown` with the reason on record; it never
//!    silently becomes a green light;
//! 5. the same input twice produces the same verdict and the same content address;
//! 6. end to end, a goal that submits for review completes on an evaluator `pass` and stays
//!    open on `fail`/`unknown`, with the verdict durable under `branch`/`evaluator_verdict`.
//!
//! Everything runs against a real store on a temporary root. The judge is a scripted provider:
//! what is under test is the pipeline around the model, not the model.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::goals::evaluator::{
    evaluate, evaluate_with_budget, read_verdict, request_for, EvaluatorCoverage, EvaluatorParse,
    EvaluatorVerdict, UNKNOWN_CANCELLED, UNKNOWN_NO_SUBJECT, UNKNOWN_SUPERSEDED,
    UNKNOWN_UNAVAILABLE, UNKNOWN_UNPROVEN,
};
use pet_harness::goals::{AcceptanceSpec, GoalBudget, GoalRecord, GoalStatus, TurnObservation};
use pet_harness::review::{
    output_budget, ReviewBudget, REVIEW_FILE_MAX_BYTES, REVIEW_MATERIAL_MAX_BYTES,
};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::Category;
use pet_kernel::ports::{
    BoxFut, FinishReason, ModelLimits, PermissionMode, Provider, ProviderError, ProviderOutcome,
    ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{NewEvent, Store, StoreOptions};

// ---------------------------------------------------------------------------
// Unit fixtures: a store, a goal, a scripted judge
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-evaluator-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:evaluator",
        "instance:evaluator",
        1,
    ))
    .expect("store opens")
}

fn identity() -> Identity {
    Identity::new(
        "profile:evaluator",
        "instance:evaluator",
        1,
        "backend:local",
        "session:evaluator",
        "branch:evaluator",
    )
    .with_turn("turn:producer")
}

fn acceptance(criteria: Value) -> AcceptanceSpec {
    serde_json::from_value(json!({"mode": "all", "criteria": criteria, "judge":"local"}))
        .expect("acceptance")
}

fn goal_record(acceptance: AcceptanceSpec) -> GoalRecord {
    GoalRecord::create(
        "goal:evaluator",
        "deliver the report",
        "workspace:evaluator",
        "config:evaluator",
        acceptance,
        GoalBudget::default(),
        true,
    )
    .expect("goal")
}

fn artifact_criterion(id: &str, path: &str) -> Value {
    artifact_criterion_required(id, path, true)
}

fn artifact_criterion_required(id: &str, path: &str, required: bool) -> Value {
    json!({
        "id": id,
        "statement": "the report is on disk",
        "required": required,
        "kind": "artifact",
        "independence": "machine",
        "evidence": {"path": path, "expect": {"exists": true, "sizeMin": 1}}
    })
}

fn rubric_criterion(id: &str, reference: &str, digest: &str) -> Value {
    json!({
        "id": id,
        "statement": "the report answers the request",
        "required": true,
        "kind": "rubric",
        "independence": "machine",
        "evidence": {
            "rubricRef": reference,
            "judgeRef": "judge:test",
            "rubricSha": digest
        }
    })
}

fn write_sized(path: &Path, bytes: usize) {
    std::fs::write(path, vec![b'a'; bytes]).expect("write the sized file");
}

fn check_criterion(id: &str) -> Value {
    json!({
        "id": id,
        "statement": "the workspace is intact",
        "required": true,
        "kind": "check",
        "independence": "machine",
        "evidence": {
            "command": ["checker"],
            "cwd": ".",
            "timeoutMs": 1000,
            "maxOutputBytes": 4096,
            "expectedExit": 0
        }
    })
}

fn scripted(answer: &str) -> Arc<ScriptedProvider> {
    Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text(answer),
    ])))
}

/// A judge whose answer is fixed, but whose request publishes a new artifact version while
/// the evaluation is in flight. This is the concurrent writer the snapshot must survive.
struct PublishingProvider {
    path: PathBuf,
    content: Vec<u8>,
    calls: AtomicUsize,
}

impl PublishingProvider {
    fn new(path: PathBuf, content: &[u8]) -> PublishingProvider {
        PublishingProvider {
            path,
            content: content.to_vec(),
            calls: AtomicUsize::new(0),
        }
    }
}

impl Provider for PublishingProvider {
    fn provider_id(&self) -> &str {
        "test-publisher"
    }

    fn default_model_id(&self) -> &str {
        "test-publisher-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ScriptedProvider::TEST_LIMITS)
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.calls.fetch_add(1, Ordering::SeqCst);
            std::fs::write(&self.path, &self.content).expect("the concurrent publish lands");
            sink.on_text(PASS);
            Ok(ProviderOutcome {
                finish_reason: FinishReason::Stop,
                usage: Usage::reported(1, 1),
                text: PASS.to_string(),
                reasoning: String::new(),
                tool_calls: Vec::new(),
                attempts: 1,
            })
        })
    }
}

/// A judge whose answer is fixed, but whose request deletes a declared artifact while the
/// evaluation is in flight. The bytes the snapshot named are gone when the answer lands, so the
/// answer is a statement about a version that no longer exists.
struct DeletingProvider {
    path: PathBuf,
    calls: AtomicUsize,
}

impl DeletingProvider {
    fn new(path: PathBuf) -> DeletingProvider {
        DeletingProvider {
            path,
            calls: AtomicUsize::new(0),
        }
    }
}

impl Provider for DeletingProvider {
    fn provider_id(&self) -> &str {
        "test-deleter"
    }

    fn default_model_id(&self) -> &str {
        "test-deleter-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ScriptedProvider::TEST_LIMITS)
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.calls.fetch_add(1, Ordering::SeqCst);
            std::fs::remove_file(&self.path).expect("the concurrent delete lands");
            sink.on_text(PASS);
            Ok(ProviderOutcome {
                finish_reason: FinishReason::Stop,
                usage: Usage::reported(1, 1),
                text: PASS.to_string(),
                reasoning: String::new(),
                tool_calls: Vec::new(),
                attempts: 1,
            })
        })
    }
}

/// A judge that returns one exact provider outcome, so a test can state the boundary facts —
/// finish reason, tool calls in the outcome, tool calls the sink already saw — without a
/// wire adapter deciding them.
struct OutcomeProvider {
    finish_reason: FinishReason,
    text: String,
    outcome_tool_calls: Vec<ToolCallDraft>,
    sink_tool_calls: Vec<ToolCallDraft>,
    calls: AtomicUsize,
}

impl OutcomeProvider {
    fn pass(finish_reason: FinishReason, tool_calls: Vec<ToolCallDraft>) -> Arc<OutcomeProvider> {
        let sink_tool_calls = tool_calls.clone();
        Arc::new(OutcomeProvider {
            finish_reason,
            text: PASS.to_string(),
            outcome_tool_calls: tool_calls,
            sink_tool_calls,
            calls: AtomicUsize::new(0),
        })
    }

    fn sink_call_only(call: ToolCallDraft) -> Arc<OutcomeProvider> {
        Arc::new(OutcomeProvider {
            finish_reason: FinishReason::Stop,
            text: PASS.to_string(),
            outcome_tool_calls: Vec::new(),
            sink_tool_calls: vec![call],
            calls: AtomicUsize::new(0),
        })
    }
}

impl Provider for OutcomeProvider {
    fn provider_id(&self) -> &str {
        "test-judge-outcome"
    }

    fn default_model_id(&self) -> &str {
        "test-judge-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ScriptedProvider::TEST_LIMITS)
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.calls.fetch_add(1, Ordering::SeqCst);
            sink.on_text(&self.text);
            for call in &self.sink_tool_calls {
                sink.on_tool_call(call.clone());
            }
            Ok(ProviderOutcome {
                finish_reason: self.finish_reason,
                usage: Usage::reported(1, 1),
                text: self.text.clone(),
                reasoning: String::new(),
                tool_calls: self.outcome_tool_calls.clone(),
                attempts: 1,
            })
        })
    }
}

fn judge_tool_call() -> ToolCallDraft {
    ToolCallDraft {
        call_index: 0,
        tool_name: "fs.write".into(),
        arguments: json!({"path": "judge-tool.txt", "content": "must not run"}),
    }
}

const PASS: &str = r#"{"verdict":"pass","reason":"the report is on disk"}"#;
const FAIL: &str = r#"{"verdict":"fail","reason":"the report does not answer the request"}"#;
const UNKNOWN: &str = r#"{"verdict":"unknown","reason":"the material settles nothing"}"#;

fn tree_digest() -> String {
    sha256_digest(b"tree")
}

// ---------------------------------------------------------------------------
// 1. Insufficient evidence is unknown
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_missing_artifact_cannot_be_passed_by_the_model_s_sentence() {
    let root = temp_root("missing-artifact");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    let provider = scripted(PASS);

    let outcome = evaluate(
        provider.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");

    assert_eq!(outcome.record.verdict, EvaluatorVerdict::Unknown);
    assert!(
        outcome
            .record
            .reason
            .as_deref()
            .is_some_and(|reason| reason.starts_with(UNKNOWN_UNPROVEN)),
        "{:?}",
        outcome.record.reason
    );
    assert_eq!(
        provider.call_count(),
        1,
        "the answer was judged against the material it lacked"
    );
    let event = store
        .event_by_id(&outcome.event_id)
        .expect("the store answers")
        .expect("the verdict event exists");
    assert_eq!(event.category, Category::Branch);
    assert_eq!(event.payload["verdict"], "unknown");
}

#[tokio::test]
async fn nothing_to_judge_is_unknown_without_asking_the_model() {
    let root = temp_root("no-subject");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    // A check criterion with no recorded evidence: the deliverable is a command's future
    // result, not material this request could read.
    let goal = goal_record(acceptance(json!([check_criterion("check")])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    let provider = scripted(PASS);

    let outcome = evaluate(
        provider.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");

    assert_eq!(outcome.record.verdict, EvaluatorVerdict::Unknown);
    assert_eq!(
        outcome.record.reason.as_deref(),
        Some(UNKNOWN_NO_SUBJECT),
        "unknown is stated, not inferred from an unanswered question"
    );
    assert_eq!(outcome.record.parse, EvaluatorParse::NotAttempted);
    assert_eq!(provider.call_count(), 0, "nothing was asked");
}

// ---------------------------------------------------------------------------
// 2. The verdict is bound to its revision and its tree
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_changed_revision_retires_the_old_verdict() {
    let root = temp_root("revision");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let digest = tree_digest();
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    assert_ne!(
        request.subject_digest, digest,
        "the evaluator names the bytes it read, not a tree digest taken elsewhere"
    );

    let judged = evaluate(
        scripted(PASS).as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");
    assert_eq!(judged.record.verdict, EvaluatorVerdict::Pass);
    assert_eq!(judged.record.subject_digest, request.subject_digest);
    let digest = judged.record.subject_digest.clone();
    assert!(judged.record.accepts(goal.revision, &digest));
    assert!(
        !judged.record.accepts(goal.revision + 1, &digest),
        "a verdict for revision 1 is not an answer about revision 2"
    );

    let recorded = read_verdict(&store, &goal.goal_id, goal.revision, &digest)
        .expect("the store answers")
        .expect("the verdict is readable");
    assert_eq!(recorded.record, judged.record);
    assert!(
        read_verdict(&store, &goal.goal_id, goal.revision + 1, &digest)
            .expect("the store answers")
            .is_none(),
        "the old verdict must not be handed out for the new revision"
    );

    let mut moved = goal.clone();
    moved.revision += 1;
    let next_request = request_for(&store, &moved, "turn:producer", &workspace);
    let next = evaluate(
        scripted(FAIL).as_ref(),
        &store,
        &identity(),
        &next_request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");
    assert_eq!(next.record.verdict, EvaluatorVerdict::Fail);
    assert_ne!(
        next.event_id, judged.event_id,
        "a new revision is a new record, not an edit of the old one"
    );
    assert_eq!(
        read_verdict(&store, &goal.goal_id, goal.revision, &digest)
            .expect("the store answers")
            .map(|outcome| outcome.record.verdict),
        Some(EvaluatorVerdict::Pass),
        "the old record still answers for the revision it judged"
    );
}

#[tokio::test]
async fn the_same_subject_is_judged_once() {
    let root = temp_root("reuse");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);

    let first = evaluate(
        scripted(PASS).as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");
    let second_judge = scripted(FAIL);
    let second = evaluate(
        second_judge.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");

    assert!(!first.reused);
    assert!(second.reused, "the recorded answer is read back");
    assert_eq!(first.record, second.record);
    assert_eq!(second_judge.call_count(), 0, "no second request is spent");
}

// ---------------------------------------------------------------------------
// 3. The request holds none of the producing conversation
// ---------------------------------------------------------------------------

#[tokio::test]
async fn the_evaluator_request_holds_no_conversation() {
    const CANARY: &str = "PRODUCER-PRIVATE-CANARY";
    let root = temp_root("isolation");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    // The producer's own words, in this branch's durable log, where any context-aware reader
    // could find them. The evaluator must not.
    store
        .append_events(vec![NewEvent::new(
            "event:producer-message",
            Category::ModelMessage,
            &identity(),
            json!({
                "requestId": "request:producer",
                "providerId": "test-scripted",
                "modelId": "test-model",
                "blocks": [{"kind": "text", "text": CANARY}]
            }),
        )])
        .expect("the producer's message is durable");
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    let provider = scripted(PASS);

    evaluate(
        provider.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");

    let asked = provider.last_request().expect("the evaluator was asked");
    assert_eq!(
        asked.messages.len(),
        1,
        "one message: the requirement and the material"
    );
    assert!(asked.tools.is_empty(), "the evaluator holds no tool");
    let prompt = &asked.messages[0].text;
    assert!(
        prompt.contains("report content"),
        "the deliverable itself is the material"
    );
    assert!(
        !prompt.contains(CANARY),
        "the producing conversation must not reach the evaluator"
    );
}

// ---------------------------------------------------------------------------
// 4. A failed or cancelled evaluation closes as unknown
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_failed_evaluation_is_unknown_and_never_a_pass() {
    let root = temp_root("failed");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::failing("the endpoint refused"),
    ])));

    let outcome = evaluate(
        provider.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");

    assert_eq!(outcome.record.verdict, EvaluatorVerdict::Unknown);
    assert_eq!(outcome.record.parse, EvaluatorParse::NotAttempted);
    assert!(
        outcome
            .record
            .reason
            .as_deref()
            .is_some_and(|reason| reason.starts_with(UNKNOWN_UNAVAILABLE)),
        "{:?}",
        outcome.record.reason
    );
    assert_eq!(provider.call_count(), 1);
    let blob = store
        .get_blob(&outcome.evidence_digest)
        .expect("the record is durable");
    let record: Value = serde_json::from_slice(&blob).expect("the record is JSON");
    assert_eq!(record["verdict"], "unknown");
}

#[tokio::test]
async fn a_judge_answer_is_accepted_only_on_a_final_stop_without_tool_calls() {
    let rejected = [
        (
            "tool-use",
            OutcomeProvider::pass(FinishReason::ToolUse, vec![judge_tool_call()]),
        ),
        (
            "length",
            OutcomeProvider::pass(FinishReason::Length, Vec::new()),
        ),
        (
            "stop-with-tool-call",
            OutcomeProvider::pass(FinishReason::Stop, vec![judge_tool_call()]),
        ),
        (
            "sink-tool-call",
            OutcomeProvider::sink_call_only(judge_tool_call()),
        ),
    ];
    for (label, provider) in rejected {
        let root = temp_root(&format!("non-final-{label}"));
        let workspace = root.join("workspace");
        std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
        let store = open_store(&root);
        let goal = goal_record(acceptance(json!([artifact_criterion(
            "file",
            "report.txt"
        )])));
        let request = request_for(&store, &goal, "turn:producer", &workspace);

        let outcome = evaluate(
            provider.as_ref(),
            &store,
            &identity(),
            &request,
            &workspace,
            CancelToken::new(),
        )
        .await
        .expect("a verdict exists");

        assert_eq!(
            outcome.record.verdict,
            EvaluatorVerdict::Unknown,
            "{label}: a pass JSON on a non-final or tool-proposing answer must not pass: {:?}",
            outcome.record
        );
        assert_eq!(
            outcome.record.parse,
            EvaluatorParse::NotAttempted,
            "{label}: the answer was rejected before parsing"
        );
        assert!(
            outcome
                .record
                .reason
                .as_deref()
                .is_some_and(|reason| reason.starts_with(UNKNOWN_UNAVAILABLE)),
            "{label}: {:?}",
            outcome.record.reason
        );
        assert_eq!(provider.calls.load(Ordering::SeqCst), 1, "{label}");
        assert!(
            !workspace.join("judge-tool.txt").exists(),
            "{label}: the judge's tool call was not executed"
        );
        let event = store
            .event_by_id(&outcome.event_id)
            .expect("the store answers")
            .expect("the verdict event exists");
        assert_eq!(event.payload["verdict"], "unknown", "{label}");
    }

    let root = temp_root("final-stop");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    let provider = OutcomeProvider::pass(FinishReason::Stop, Vec::new());
    let outcome = evaluate(
        provider.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");
    assert_eq!(outcome.record.verdict, EvaluatorVerdict::Pass);
    assert_eq!(outcome.record.parse, EvaluatorParse::Parsed);
    assert_eq!(provider.calls.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn a_cancelled_evaluation_is_unknown_without_a_request() {
    let root = temp_root("cancelled");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    let provider = scripted(PASS);
    let cancel = CancelToken::new();
    assert!(cancel.cancel("test", "2026-12-13T00:00:00.000Z"));

    let outcome = evaluate(
        provider.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        cancel,
    )
    .await
    .expect("a verdict exists");

    assert_eq!(outcome.record.verdict, EvaluatorVerdict::Unknown);
    assert_eq!(outcome.record.reason.as_deref(), Some(UNKNOWN_CANCELLED));
    assert_eq!(
        provider.call_count(),
        0,
        "a cancelled evaluation asks nothing"
    );
}

// ---------------------------------------------------------------------------
// 5. The same input produces the same verdict
// ---------------------------------------------------------------------------

#[tokio::test]
async fn the_same_input_produces_the_same_verdict() {
    let mut outcomes = Vec::new();
    for label in ["determinism-a", "determinism-b"] {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
        let store = open_store(&root);
        let goal = goal_record(acceptance(json!([artifact_criterion(
            "file",
            "report.txt"
        )])));
        let request = request_for(&store, &goal, "turn:producer", &workspace);
        outcomes.push(
            evaluate(
                scripted(UNKNOWN).as_ref(),
                &store,
                &identity(),
                &request,
                &workspace,
                CancelToken::new(),
            )
            .await
            .expect("a verdict exists"),
        );
    }

    assert_eq!(outcomes[0].record, outcomes[1].record);
    assert_eq!(
        outcomes[0].evidence_digest, outcomes[1].evidence_digest,
        "the same answer about the same subject is the same record"
    );
    assert_eq!(outcomes[0].record.verdict, EvaluatorVerdict::Unknown);
}

// ---------------------------------------------------------------------------
// 5b. Incomplete material is unknown, and the snapshot is the only subject
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_truncated_required_artifact_is_unknown() {
    // Neither answer may rest on a prefix: a `pass` over half a deliverable is not a pass,
    // and a `fail` over half a deliverable is not a statement about the whole either.
    for (label, answer) in [("pass", PASS), ("fail", FAIL)] {
        let root = temp_root(&format!("truncated-required-{label}"));
        let workspace = root.join("workspace");
        // One byte past the per-file bound: the judge would see a prefix, not the deliverable.
        write_sized(
            &workspace.join("report.txt"),
            REVIEW_FILE_MAX_BYTES as usize + 1,
        );
        let store = open_store(&root);
        let goal = goal_record(acceptance(json!([artifact_criterion(
            "file",
            "report.txt"
        )])));
        let request = request_for(&store, &goal, "turn:producer", &workspace);
        assert!(
            request.artifacts[0].truncated,
            "{label}: the fixture must actually truncate the artifact"
        );

        let outcome = evaluate(
            scripted(answer).as_ref(),
            &store,
            &identity(),
            &request,
            &workspace,
            CancelToken::new(),
        )
        .await
        .expect("a verdict exists");

        assert_eq!(
            outcome.record.verdict,
            EvaluatorVerdict::Unknown,
            "{label}: a prefix is not the deliverable: {:?}",
            outcome.record.reason
        );
        assert!(
            outcome
                .record
                .reason
                .as_deref()
                .is_some_and(|reason| reason.starts_with(UNKNOWN_UNPROVEN)),
            "{label}: {:?}",
            outcome.record.reason
        );
        assert!(
            outcome.record.material.truncated,
            "{label}: the record states that the material was cut"
        );
    }
}

#[tokio::test]
async fn a_truncated_rubric_is_unknown() {
    let root = temp_root("truncated-rubric");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    let rubric = vec![b'r'; REVIEW_MATERIAL_MAX_BYTES + 1];
    let sha = sha256_digest(&rubric);
    store.put_blob(&rubric).expect("the rubric is durable");
    let goal = goal_record(acceptance(json!([rubric_criterion(
        "quality",
        &format!("blob:{sha}"),
        &sha
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    assert!(
        request.rubrics[0].verified,
        "the fixture is a correctly pinned rubric"
    );
    assert!(
        request.rubrics[0].truncated,
        "the fixture must actually cut the rubric text"
    );

    let outcome = evaluate(
        scripted(PASS).as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");

    assert_eq!(outcome.record.verdict, EvaluatorVerdict::Unknown);
    assert!(
        outcome
            .record
            .reason
            .as_deref()
            .is_some_and(|reason| reason.starts_with(UNKNOWN_UNPROVEN)),
        "{:?}",
        outcome.record.reason
    );
}

#[tokio::test]
async fn a_truncated_artifact_that_is_not_required_does_not_void_the_verdict() {
    let root = temp_root("truncated-optional");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    write_sized(
        &workspace.join("appendix.bin"),
        REVIEW_FILE_MAX_BYTES as usize + 1,
    );
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([
        artifact_criterion_required("appendix", "appendix.bin", false),
        artifact_criterion("file", "report.txt")
    ])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    assert!(
        request
            .artifacts
            .iter()
            .any(|artifact| artifact.path == "appendix.bin" && artifact.truncated),
        "the fixture must actually truncate the optional artifact"
    );

    let outcome = evaluate(
        scripted(PASS).as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");

    assert_eq!(
        outcome.record.verdict,
        EvaluatorVerdict::Pass,
        "an optional deliverable's truncation must not void a verdict about the required one: {:?}",
        outcome.record.reason
    );
}

#[tokio::test]
async fn the_material_budget_boundary_cuts_optional_material_before_required() {
    let filler = REVIEW_FILE_MAX_BYTES as usize;
    let remaining = REVIEW_MATERIAL_MAX_BYTES - 2 * filler;
    for (label, extra, optional_truncated) in
        [("exact", 0usize, 0usize), ("one-over", 1usize, 1usize)]
    {
        let root = temp_root(&format!("budget-{label}"));
        let workspace = root.join("workspace");
        write_sized(&workspace.join("filler-a.bin"), filler);
        write_sized(&workspace.join("filler-b.bin"), filler);
        write_sized(&workspace.join("report.txt"), remaining + extra);
        let store = open_store(&root);
        let goal = goal_record(acceptance(json!([
            artifact_criterion_required("filler-a", "filler-a.bin", false),
            artifact_criterion_required("filler-b", "filler-b.bin", false),
            artifact_criterion("file", "report.txt"),
        ])));
        let request = request_for(&store, &goal, "turn:producer", &workspace);
        let report = request
            .artifacts
            .iter()
            .find(|artifact| artifact.path == "report.txt")
            .expect("the required artifact is in the request");
        assert!(
            !report.truncated,
            "{label}: the required artifact keeps its budget before optional material"
        );
        assert_eq!(
            report.content.len(),
            remaining + extra,
            "{label}: the required artifact's whole content survives"
        );
        assert_eq!(
            request
                .artifacts
                .iter()
                .filter(|artifact| artifact.criterion_id != "file" && artifact.truncated)
                .count(),
            optional_truncated,
            "{label}: the overage lands on optional material"
        );

        let outcome = evaluate(
            scripted(PASS).as_ref(),
            &store,
            &identity(),
            &request,
            &workspace,
            CancelToken::new(),
        )
        .await
        .expect("a verdict exists");

        assert_eq!(
            outcome.record.verdict,
            EvaluatorVerdict::Pass,
            "{label}: optional truncation cannot void the required verdict: {:?}",
            outcome.record.reason
        );
    }
}

/// The goal objective is the authoritative requirement the criteria are supposed to cover.
/// A criterion list that omits a requirement must not hide it from the evaluator, and a goal
/// whose objective changed is a different subject even when the criteria and files match.
#[tokio::test]
async fn the_goal_objective_is_the_evaluated_subject_even_when_criteria_omit_part_of_it() {
    let root = temp_root("goal-objective");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let mut goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    goal.objective = "Deliver section A and section B".into();
    let request = request_for(&store, &goal, "turn:producer", &workspace);

    let provider = scripted(PASS);
    evaluate(
        provider.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");
    let asked = provider.last_request().expect("the evaluator was asked");
    let prompt = &asked.messages[0].text;
    assert!(
        prompt.contains("Deliver section A and section B"),
        "the evaluator must see the authoritative goal objective, including requirement B: {prompt}"
    );
    assert!(
        prompt.contains("section B"),
        "requirement B must reach the evaluation input: {prompt}"
    );

    let same = goal.clone();
    let same_request = request_for(&store, &same, "turn:producer", &workspace);
    assert_eq!(
        request.subject_digest, same_request.subject_digest,
        "the same goal subject keeps the same snapshot digest"
    );

    let mut changed = goal.clone();
    changed.objective = "Deliver section A only".into();
    let changed_request = request_for(&store, &changed, "turn:producer", &workspace);
    assert_ne!(
        request.subject_digest, changed_request.subject_digest,
        "changing the authoritative goal objective changes the subject digest"
    );
}

/// Only the current goal revision's objective, source and evidence enter the request. Earlier
/// rows in the goal revision chain must not leak into the prompt or the subject digest.
#[tokio::test]
async fn earlier_goal_revisions_do_not_leak_into_the_request_or_digest() {
    use pet_harness::goals::fold::GoalCreator;
    use pet_harness::goals::{Evidence, GoalService, Independence};

    let root = temp_root("goal-revisions");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let old_evidence = store
        .put_blob(b"OLD-REVISION-EVIDENCE")
        .expect("evidence blob")
        .digest;
    let service = GoalService::new(store.clone());
    let mut old = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    old.created_by = Some(GoalCreator::Model);
    old.basis_event_id = Some("event:user-intent-old".into());
    old.objective = "OLD-REVISION-OBJECTIVE section A".into();
    service
        .save(old.clone(), None, "create:old-revision")
        .expect("old revision saved");

    let mut current = old.clone();
    current.revision = 2;
    current.objective = "CURRENT-OBJECTIVE section A and section B".into();
    current.evidence = vec![Evidence {
        criterion_id: "file".into(),
        goal_revision: 1,
        workspace_digest: tree_digest(),
        attempt: 1,
        evidence_ref: old_evidence,
        independence: Independence::Machine,
        passed: true,
        proof_source: Some(pet_harness::goals::ProofSource::verifier(
            pet_loop::verify::ARTIFACT_VERIFIER_ID,
            pet_loop::verify::ARTIFACT_VERIFIER_VERSION,
        )),
    }];
    service
        .save(current.clone(), Some(1), "update:current-revision")
        .expect("current revision saved");

    let request = request_for(&store, &current, "turn:producer", &workspace);
    assert_eq!(request.goal_revision, 2);
    assert_eq!(request.goal_objective, current.objective);
    assert_eq!(
        request.goal_source.created_by,
        Some(GoalCreator::Model),
        "the revision source is read from the goal record"
    );
    assert_eq!(
        request.goal_source.basis_event_id.as_deref(),
        Some("event:user-intent-old")
    );
    assert!(
        request.evidence.is_empty(),
        "an earlier revision's evidence is not part of this revision's request: {:?}",
        request.evidence
    );

    let provider = scripted(PASS);
    evaluate(
        provider.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");
    let asked = provider.last_request().expect("the evaluator was asked");
    let prompt = &asked.messages[0].text;
    assert!(
        prompt.contains("CURRENT-OBJECTIVE section A and section B"),
        "the current goal text reaches the evaluator: {prompt}"
    );
    assert!(
        !prompt.contains("OLD-REVISION-OBJECTIVE"),
        "an earlier revision's objective must not leak: {prompt}"
    );
    assert!(
        !prompt.contains("OLD-REVISION-EVIDENCE"),
        "an earlier revision's evidence must not leak: {prompt}"
    );

    let mut without_old_evidence = current.clone();
    without_old_evidence.evidence.clear();
    let isolated = request_for(&store, &without_old_evidence, "turn:producer", &workspace);
    assert_eq!(
        request.subject_digest, isolated.subject_digest,
        "earlier revision evidence cannot change the current subject digest"
    );
}

/// Coverage findings use the existing three-valued verdict and reason channel: confirmed
/// required gaps become `fail`, missing required evidence becomes `unknown`, and optional or
/// out-of-scope advice leaves a passing verdict alone.
#[tokio::test]
async fn coverage_findings_map_to_verdict_and_reason_without_blocking_optional_advice() {
    let cases = [
        (
            "required-gap",
            r#"{"verdict":"pass","reason":"looks complete","findings":[{"criterionId":"goal","coverage":"required_gap","message":"section B has no criterion"}]}"#,
            EvaluatorVerdict::Fail,
            EvaluatorCoverage::RequiredGap,
            Some("required goal coverage gap"),
        ),
        (
            "missing-evidence",
            r#"{"verdict":"pass","reason":"looks complete","findings":[{"criterionId":"goal","coverage":"missing_evidence","message":"section B proof is missing"}]}"#,
            EvaluatorVerdict::Unknown,
            EvaluatorCoverage::MissingEvidence,
            Some("required evidence missing"),
        ),
        (
            "optional-and-out-of-scope",
            r#"{"verdict":"pass","reason":"all required requirements covered","findings":[{"criterionId":"goal","coverage":"optional_suggestion","message":"could add a chart"},{"criterionId":"goal","coverage":"out_of_scope","message":"unrelated file"}]}"#,
            EvaluatorVerdict::Pass,
            EvaluatorCoverage::OptionalSuggestion,
            None,
        ),
    ];
    for (label, answer, expected_verdict, expected_coverage, expected_reason) in cases {
        let root = temp_root(&format!("coverage-{label}"));
        let workspace = root.join("workspace");
        std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
        let store = open_store(&root);
        let mut goal = goal_record(acceptance(json!([artifact_criterion(
            "file",
            "report.txt"
        )])));
        goal.objective = "Deliver section A and section B".into();
        let request = request_for(&store, &goal, "turn:producer", &workspace);

        let outcome = evaluate(
            scripted(answer).as_ref(),
            &store,
            &identity(),
            &request,
            &workspace,
            CancelToken::new(),
        )
        .await
        .expect("a verdict exists");
        assert_eq!(
            outcome.record.verdict, expected_verdict,
            "{label}: {:?}",
            outcome.record.reason
        );
        assert_eq!(
            outcome.record.findings[0].coverage,
            Some(expected_coverage),
            "{label}: {:?}",
            outcome.record.findings
        );
        if let Some(expected_reason) = expected_reason {
            let reason = outcome.record.reason.as_deref().unwrap_or_default();
            assert!(
                reason.contains(expected_reason),
                "{label}: the reason maps the coverage finding forward: {reason}"
            );
        }
        if label == "optional-and-out-of-scope" {
            assert!(
                outcome
                    .record
                    .findings
                    .iter()
                    .any(|finding| finding.coverage == Some(EvaluatorCoverage::OutOfScope)),
                "{label}: out-of-scope advice stays advice: {:?}",
                outcome.record.findings
            );
        }
    }
}

/// Evaluates one answer against a real artifact so parsing and the coverage guard are both
/// exercised through the public `evaluate` path.
async fn judged_answer(
    label: &str,
    answer: &str,
) -> pet_harness::goals::evaluator::EvaluatorOutcome {
    let root = temp_root(&format!("parse-{label}"));
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let mut goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    goal.objective = "Deliver section A and section B".into();
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    evaluate(
        scripted(answer).as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists")
}

#[tokio::test]
async fn blocking_coverage_findings_survive_missing_or_empty_auxiliary_fields() {
    let cases = [
        (
            "required-gap-empty-message",
            r#"{"verdict":"pass","reason":"looks good","findings":[{"criterionId":"goal","coverage":"required_gap","message":""}]}"#,
            EvaluatorVerdict::Fail,
            EvaluatorCoverage::RequiredGap,
            "required goal coverage gap",
        ),
        (
            "required-gap-no-auxiliary-fields",
            r#"{"verdict":"pass","findings":[{"coverage":"required_gap"}]}"#,
            EvaluatorVerdict::Fail,
            EvaluatorCoverage::RequiredGap,
            "required goal coverage gap",
        ),
        (
            "missing-evidence-missing-message",
            r#"{"verdict":"pass","findings":[{"coverage":"missing_evidence"}]}"#,
            EvaluatorVerdict::Unknown,
            EvaluatorCoverage::MissingEvidence,
            "required evidence missing",
        ),
        (
            "missing-evidence-empty-message",
            r#"{"verdict":"pass","reason":"looks good","findings":[{"criterionId":"goal","coverage":"missing_evidence","message":"   "}]}"#,
            EvaluatorVerdict::Unknown,
            EvaluatorCoverage::MissingEvidence,
            "required evidence missing",
        ),
        (
            "required-gap-non-string-auxiliary-fields",
            r#"{"verdict":"pass","findings":[{"criterionId":7,"coverage":"required_gap","message":false}]}"#,
            EvaluatorVerdict::Fail,
            EvaluatorCoverage::RequiredGap,
            "required goal coverage gap",
        ),
        (
            "missing-evidence-null-message",
            r#"{"verdict":"pass","findings":[{"criterionId":"","coverage":"missing_evidence","message":null}]}"#,
            EvaluatorVerdict::Unknown,
            EvaluatorCoverage::MissingEvidence,
            "required evidence missing",
        ),
    ];
    for (label, answer, expected_verdict, expected_coverage, expected_reason) in cases {
        let outcome = judged_answer(label, answer).await;
        let record = &outcome.record;
        assert_eq!(record.verdict, expected_verdict, "{label}: {record:?}");
        assert_eq!(record.parse, EvaluatorParse::Parsed, "{label}: {record:?}");
        assert_eq!(record.findings.len(), 1, "{label}: {:?}", record.findings);
        assert_eq!(
            record.findings[0].coverage,
            Some(expected_coverage),
            "{label}: {:?}",
            record.findings
        );
        assert_eq!(record.findings[0].criterion_id, "goal", "{label}");
        let reason = record.reason.as_deref().unwrap_or_default();
        assert!(reason.contains(expected_reason), "{label}: {reason}");
    }
}

#[tokio::test]
async fn only_a_complete_json_object_or_code_fence_is_an_answer() {
    let rejected = [
        (
            "prose-example",
            r#"I cannot verify the deliverable. Example only: {"verdict":"pass"}"#,
        ),
        ("leading-prose", r#"Here is my verdict: {"verdict":"pass"}"#),
        (
            "trailing-prose",
            "{\"verdict\":\"pass\"}\nThat is my answer.",
        ),
        ("two-objects", r#"{"verdict":"pass"}{"verdict":"fail"}"#),
        (
            "prose-before-fence",
            "Here is my answer:\n```json\n{\"verdict\":\"pass\"}\n```",
        ),
        (
            "prose-after-fence",
            "```json\n{\"verdict\":\"pass\"}\n```\nThat is my answer.",
        ),
        ("json-array", r#"["pass"]"#),
    ];
    for (label, answer) in rejected {
        let outcome = judged_answer(label, answer).await;
        let record = &outcome.record;
        assert_eq!(
            record.verdict,
            EvaluatorVerdict::Unknown,
            "{label}: an embedded example must never pass: {record:?}"
        );
        assert_eq!(record.parse, EvaluatorParse::Unparsable, "{label}");
        assert!(record.parse_reason.is_some(), "{label}");
        assert_eq!(
            record.raw, answer,
            "{label}: the raw answer stays on record"
        );
        assert!(record.findings.is_empty(), "{label}");
    }
}

#[tokio::test]
async fn complete_json_objects_fences_and_empty_findings_are_parsed() {
    let cases = [
        (
            "plain-pass",
            r#"{"verdict":"pass","reason":"ok","findings":[]}"#,
            EvaluatorVerdict::Pass,
        ),
        (
            "plain-without-findings-field",
            r#"{"verdict":"pass","reason":"ok"}"#,
            EvaluatorVerdict::Pass,
        ),
        (
            "fenced-json",
            "```json\n{\"verdict\":\"pass\",\"reason\":\"ok\",\"findings\":[]}\n```",
            EvaluatorVerdict::Pass,
        ),
        (
            "fenced-plain",
            "```\n{\"verdict\":\"fail\",\"reason\":\"nope\"}\n```",
            EvaluatorVerdict::Fail,
        ),
        (
            "fenced-tag-space",
            "``` json\n{\"verdict\":\"unknown\",\"reason\":\"cannot tell\"}\n```",
            EvaluatorVerdict::Unknown,
        ),
    ];
    for (label, answer, expected) in cases {
        let outcome = judged_answer(label, answer).await;
        let record = &outcome.record;
        assert_eq!(record.verdict, expected, "{label}: {record:?}");
        assert_eq!(
            record.parse,
            EvaluatorParse::Parsed,
            "{label}: {:?}",
            record.parse_reason
        );
        assert!(record.findings.is_empty(), "{label}: {:?}", record.findings);
    }

    let fenced = judged_answer(
        "fenced-required-gap",
        "```json\n{\"verdict\":\"pass\",\"findings\":[{\"coverage\":\"required_gap\",\"message\":\"\"}]}\n```",
    )
    .await;
    assert_eq!(fenced.record.verdict, EvaluatorVerdict::Fail);
    assert_eq!(fenced.record.parse, EvaluatorParse::Parsed);
    assert_eq!(fenced.record.findings.len(), 1);
    assert_eq!(
        fenced.record.findings[0].coverage,
        Some(EvaluatorCoverage::RequiredGap)
    );
}

#[tokio::test]
async fn non_string_or_unknown_coverage_is_unparsable_unknown_never_pass() {
    let rejected = [
        (
            "number",
            r#"{"verdict":"pass","findings":[{"criterionId":"goal","message":"gap","coverage":42}]}"#,
        ),
        (
            "array",
            r#"{"verdict":"pass","findings":[{"criterionId":"goal","message":"gap","coverage":["required_gap"]}]}"#,
        ),
        (
            "object",
            r#"{"verdict":"pass","findings":[{"criterionId":"goal","message":"gap","coverage":{"kind":"required_gap"}}]}"#,
        ),
        (
            "null",
            r#"{"verdict":"pass","findings":[{"criterionId":"goal","message":"gap","coverage":null}]}"#,
        ),
        (
            "boolean",
            r#"{"verdict":"pass","findings":[{"criterionId":"goal","message":"gap","coverage":true}]}"#,
        ),
        (
            "unknown-string",
            r#"{"verdict":"pass","findings":[{"criterionId":"goal","message":"gap","coverage":"blocking"}]}"#,
        ),
        (
            "empty-string",
            r#"{"verdict":"pass","findings":[{"criterionId":"goal","message":"gap","coverage":""}]}"#,
        ),
        (
            "non-array-findings",
            r#"{"verdict":"pass","findings":{"coverage":"required_gap"}}"#,
        ),
        ("null-findings", r#"{"verdict":"pass","findings":null}"#),
        (
            "string-findings",
            r#"{"verdict":"pass","findings":"required_gap"}"#,
        ),
        (
            "non-object-finding",
            r#"{"verdict":"pass","findings":["required_gap"]}"#,
        ),
    ];
    for (label, answer) in rejected {
        let outcome = judged_answer(label, answer).await;
        let record = &outcome.record;
        assert_eq!(
            record.verdict,
            EvaluatorVerdict::Unknown,
            "{label}: an unreadable coverage must never pass: {record:?}"
        );
        assert_eq!(record.parse, EvaluatorParse::Unparsable, "{label}");
        assert!(record.parse_reason.is_some(), "{label}");
        assert!(!record.verdict.is_pass(), "{label}");
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn blocking_coverage_without_messages_and_prose_examples_never_complete_a_local_goal() {
    let objective = "Deliver section A and section B";
    let cases = [
        (
            "e2e-required-gap-empty-message",
            r#"{"verdict":"pass","reason":"looks good","findings":[{"criterionId":"goal","coverage":"required_gap","message":""}]}"#,
            EvaluatorVerdict::Fail,
            "required goal coverage gap",
        ),
        (
            "e2e-missing-evidence-no-message",
            r#"{"verdict":"pass","findings":[{"coverage":"missing_evidence"}]}"#,
            EvaluatorVerdict::Unknown,
            "required evidence missing",
        ),
        (
            "e2e-prose-example",
            r#"I cannot verify the deliverable. Example only: {"verdict":"pass"}"#,
            EvaluatorVerdict::Unknown,
            "",
        ),
    ];
    for (label, answer, expected_verdict, expected_reason) in cases {
        let (fixture, id) = review_local_goal_with_criteria(
            label,
            objective,
            json!([artifact_criterion("file", "report.txt")]),
            answer,
        )
        .await;
        let service = pet_harness::goals::GoalService::new(fixture.harness.store().clone());
        let (_, goal) = service
            .read(&id)
            .expect("goal read")
            .expect("the goal is stored");
        assert_ne!(
            goal.status,
            GoalStatus::Completed,
            "{label}: the verdict must block completion: {} ({:?})",
            goal.next_action,
            goal.last_review
        );
        let review = goal.last_review.as_ref().expect("the review landed");
        assert_eq!(review.verdict, expected_verdict, "{label}");
        assert!(review.coverage_judged, "{label}");
        if !expected_reason.is_empty() {
            assert!(
                goal.next_action.contains(expected_reason),
                "{label}: {}",
                goal.next_action
            );
        }
        let digest = goal
            .evidence
            .iter()
            .find(|item| item.criterion_id == "file")
            .map(|item| item.workspace_digest.clone())
            .expect("artifact evidence names the judged tree");
        assert!(
            !goal.covered_on_resume(&fixture.workspace, &digest),
            "{label}: resume must not bypass the verdict"
        );
    }
}

#[tokio::test]
async fn the_snapshot_digest_names_the_bytes_that_were_read() {
    let root = temp_root("snapshot-digest");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));

    let first = request_for(&store, &goal, "turn:producer", &workspace);
    let second = request_for(&store, &goal, "turn:producer", &workspace);
    assert_eq!(
        first.subject_digest, second.subject_digest,
        "the same bytes must name the same subject"
    );

    std::fs::write(workspace.join("report.txt"), b"a different report").expect("rewrite");
    let changed = request_for(&store, &goal, "turn:producer", &workspace);
    assert_ne!(
        first.subject_digest, changed.subject_digest,
        "a different deliverable must not reuse the old subject"
    );
}

#[tokio::test]
async fn a_publish_during_the_evaluation_voids_the_verdict() {
    let root = temp_root("publish-during");
    let workspace = root.join("workspace");
    let report = workspace.join("report.txt");
    std::fs::write(&report, b"first version").expect("write");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    let snapshot = request.subject_digest.clone();
    let provider = PublishingProvider::new(report, b"published while judging");

    let outcome = evaluate(
        &provider,
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");

    assert_eq!(provider.calls.load(Ordering::SeqCst), 1);
    assert_eq!(
        outcome.record.verdict,
        EvaluatorVerdict::Unknown,
        "a pass over bytes that no longer exist is not a pass: {:?}",
        outcome.record.reason
    );
    assert!(
        outcome
            .record
            .reason
            .as_deref()
            .is_some_and(|reason| reason.starts_with(UNKNOWN_SUPERSEDED)),
        "{:?}",
        outcome.record.reason
    );
    assert_eq!(
        outcome.record.subject_digest, snapshot,
        "the void verdict still names the snapshot it judged"
    );
    assert_eq!(
        read_verdict(&store, &goal.goal_id, goal.revision, &snapshot)
            .expect("the store answers")
            .map(|recorded| recorded.record.verdict),
        Some(EvaluatorVerdict::Unknown),
        "the void verdict is what is durable for the old snapshot"
    );
}

/// The other way the judged bytes can stop existing: the declared artifact is deleted while the
/// model is answering. A pass over a file that is gone is not a pass, and the snapshot the
/// verdict names is still the one that was read — the record does not silently rebind to the
/// newer (empty) state of the workspace.
#[tokio::test]
async fn a_delete_during_the_evaluation_voids_the_verdict() {
    let root = temp_root("delete-during");
    let workspace = root.join("workspace");
    let report = workspace.join("report.txt");
    std::fs::write(&report, b"the only version").expect("write");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    let snapshot = request.subject_digest.clone();
    let written = sha256_digest(b"the only version");
    assert_eq!(
        request.artifacts[0].digest.as_deref(),
        Some(written.as_str()),
        "the fixture must have read the artifact before it is deleted"
    );
    let provider = DeletingProvider::new(report.clone());

    let outcome = evaluate(
        &provider,
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");

    assert!(
        !report.exists(),
        "the fixture must actually delete the artifact"
    );
    assert_eq!(provider.calls.load(Ordering::SeqCst), 1);
    assert_eq!(
        outcome.record.verdict,
        EvaluatorVerdict::Unknown,
        "a pass over bytes that no longer exist is not a pass: {:?}",
        outcome.record.reason
    );
    let reason = outcome
        .record
        .reason
        .as_deref()
        .expect("a reason is stated");
    assert!(
        reason.starts_with(UNKNOWN_SUPERSEDED),
        "the reason says the snapshot is void: {reason}"
    );
    assert!(
        reason.contains("report.txt"),
        "the reason names the artifact that went away: {reason}"
    );
    assert_eq!(
        outcome.record.subject_digest, snapshot,
        "the void verdict still names the bytes it judged"
    );
    assert_eq!(
        outcome.record.material.artifacts,
        ["report.txt"],
        "the snapshot on record still holds the artifact it read"
    );
    assert_eq!(
        read_verdict(&store, &goal.goal_id, goal.revision, &snapshot)
            .expect("the store answers")
            .map(|recorded| recorded.record.verdict),
        Some(EvaluatorVerdict::Unknown),
        "the void verdict is what is durable for the deleted artifact's snapshot"
    );
    let after = request_for(&store, &goal, "turn:producer", &workspace);
    assert_ne!(
        after.subject_digest, snapshot,
        "a workspace without the artifact is a different subject"
    );
    assert_eq!(
        read_verdict(&store, &goal.goal_id, goal.revision, &after.subject_digest)
            .expect("the store answers"),
        None,
        "the void verdict is not an answer about the newer subject"
    );
}

#[tokio::test]
async fn the_evaluator_request_uses_the_review_budget_and_declared_output_ceiling() {
    let root = temp_root("deadline");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    let provider = scripted(PASS);

    let outcome = evaluate(
        provider.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
    )
    .await
    .expect("a verdict exists");

    let asked = provider.last_request().expect("the evaluator was asked");
    assert_eq!(
        asked.deadline_ms, None,
        "no fixed wall-clock deadline by default; idle/progress and provider transport bound it"
    );
    assert_eq!(
        asked.max_tokens,
        output_budget(provider.as_ref(), None),
        "the model's declared output ceiling is used instead of a global 2048 cap"
    );
    assert_eq!(
        outcome.record.judge.max_tokens,
        ScriptedProvider::TEST_LIMITS.max_output_tokens
    );
    assert_eq!(outcome.record.judge.deadline_ms, None);
    assert_eq!(
        outcome.record.judge.idle_ms,
        Some(pet_harness::review::DEFAULT_REVIEW_IDLE_MS)
    );
}

#[tokio::test]
async fn a_large_declared_output_ceiling_and_configured_budget_are_honoured_by_the_evaluator() {
    let root = temp_root("output-budget");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    let provider = Arc::new(ScriptedProvider::new(
        Script::new(vec![ScriptedTurn::text(PASS)]).with_limits(ModelLimits {
            context_window: 1_048_576,
            max_output_tokens: 393_216,
        }),
    ));
    let budget = ReviewBudget {
        deadline_ms: Some(600_000),
        idle_ms: Some(123_456),
        max_output_tokens: None,
    };

    let outcome = evaluate_with_budget(
        provider.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
        &budget,
    )
    .await
    .expect("a verdict exists");

    let asked = provider.last_request().expect("the evaluator was asked");
    assert_eq!(
        asked.max_tokens, 393_216,
        "a model declaring 393216 output tokens is not clipped to 2048"
    );
    assert_eq!(
        asked.deadline_ms,
        Some(600_000),
        "the configured backstop reaches the provider as stated"
    );
    assert_eq!(outcome.record.judge.max_tokens, 393_216);
    assert_eq!(outcome.record.judge.deadline_ms, Some(600_000));
    assert_eq!(outcome.record.judge.idle_ms, Some(123_456));

    // A configured cap narrows the declaration; it never raises a smaller one.
    let root = temp_root("output-cap");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
    let store = open_store(&root);
    let goal = goal_record(acceptance(json!([artifact_criterion(
        "file",
        "report.txt"
    )])));
    let request = request_for(&store, &goal, "turn:producer", &workspace);
    let provider = Arc::new(ScriptedProvider::new(
        Script::new(vec![ScriptedTurn::text(PASS)]).with_limits(ModelLimits {
            context_window: 1_048_576,
            max_output_tokens: 393_216,
        }),
    ));
    let budget = ReviewBudget {
        max_output_tokens: Some(4_096),
        ..ReviewBudget::default()
    };
    evaluate_with_budget(
        provider.as_ref(),
        &store,
        &identity(),
        &request,
        &workspace,
        CancelToken::new(),
        &budget,
    )
    .await
    .expect("a verdict exists");
    assert_eq!(provider.last_request().expect("asked").max_tokens, 4_096);
}

// ---------------------------------------------------------------------------
// 6. End to end: a review submission completes only on an evaluator pass
// ---------------------------------------------------------------------------

const GOAL_INTENT: &str = "Deliver an approved report";

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    provider: Arc<ScriptedProvider>,
    harness: Arc<Harness>,
    identity: Identity,
}

impl Fixture {
    fn new(label: &str, script: Script) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let provider = Arc::new(ScriptedProvider::new(script));
        let mut config = HarnessConfig::new(&root, &workspace);
        config.profile_id = "profile:evaluator-e2e".to_string();
        config.workspace_id = "workspace:evaluator-e2e".to_string();
        // The artifact criterion is evaluated by the built binary, exactly as a deployment
        // would: the test process has no such subcommand.
        config.artifact_verifier_exe = Some(PathBuf::from(env!("CARGO_BIN_EXE_pet-harness")));
        // goal.create and fs.write are side-effecting tools; the broker below allows them.
        config.loop_config.mode = PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        // The goal runner's own broker is the deployment's workflow policy, not the per-turn
        // scripted broker: a host that lets an unattended goal write its deliverable says so
        // here, or the write is refused before the evaluator has anything to read.
        config.workflow = ApprovalPolicy::Allow;
        // The school is switched on below only so the goal evaluator can resolve its
        // `reviewer` role; these tests count the evaluator's own reviewer requests, so the
        // parent turn's automatic fish reviewer stays off.
        config.fish_auto_review = false;
        let harness = Harness::open(config)
            .expect("the harness opens")
            .with_provider(provider.clone());
        let identity = harness.instance_identity().with_turn("turn:create");
        Fixture {
            root,
            workspace,
            provider,
            harness: Arc::new(harness),
            identity,
        }
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn with_provider(mut self, provider: Arc<ScriptedProvider>) -> Fixture {
        self.harness = Arc::new(
            Arc::try_unwrap(self.harness)
                .ok()
                .expect("the harness is not shared yet")
                .with_provider(provider.clone()),
        );
        self.provider = provider;
        self
    }
}

/// The acceptance the local path creates from the model's own turn: two criteria, no judge
/// field, so the record falls back to the `local` default those goals have always had.
fn local_acceptance_criteria(rubric_ref: &str, rubric_sha: &str) -> Value {
    json!([
        artifact_criterion("file", "report.txt"),
        rubric_criterion("quality", rubric_ref, rubric_sha)
    ])
}

/// One goal the model creates in a turn and submits for review in the next, judged by `answer`
/// through the compatibility (`local`) evaluator that runs in-process after the turn.
async fn review_goal(label: &str, answer: &str) -> (Fixture, String) {
    review_goal_with_judge(label, ScriptedTurn::text(answer)).await
}

async fn review_goal_with_judge(label: &str, judge: ScriptedTurn) -> (Fixture, String) {
    let rubric = b"The report must state what was delivered and why.";
    let rubric_sha = sha256_digest(rubric);
    let mut fixture = Fixture::new(
        &format!("{label}-create"),
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.create".into(),
                arguments: json!({
                    "objective": "Deliver an approved report",
                    "basis": GOAL_INTENT,
                    "criteria": local_acceptance_criteria(
                        &format!("blob:{rubric_sha}"),
                        &rubric_sha
                    ),
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("ok"),
        ]),
    );
    // The pinned rubric lives in this store, as a real goal's rubric does.
    let blob = fixture
        .harness
        .store()
        .put_blob(rubric)
        .expect("the rubric is durable");
    assert_eq!(blob.digest, rubric_sha);
    fixture
        .harness
        .run_once(
            fixture.identity.clone(),
            "submission:create",
            &json!({"text": GOAL_INTENT}),
            fixture.control(),
        )
        .await
        .expect("the creating turn runs");
    let id = fixture
        .harness
        .store()
        .goal_list(10)
        .expect("goals list")
        .into_iter()
        .next()
        .expect("the goal was created")
        .goal_id;

    let writer = fixture.workspace.join("report.txt");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({"path": writer, "content": "report content"}),
            delay_ms: None,
        }]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "goal.update".into(),
            arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
            delay_ms: None,
        }]),
        // The producer's answer. It is the canary the evaluator must never see.
        ScriptedTurn::text("PRODUCER-PRIVATE-ANSWER"),
        // The evaluator's request is the fourth one.
        judge,
    ]);
    let provider = Arc::new(ScriptedProvider::new(script));
    fixture = fixture.with_provider(provider);
    fixture
        .harness
        .run_once(
            fixture.identity.clone().with_turn("turn:review"),
            "submission:review",
            &json!({"text": "finish the goal"}),
            fixture.control(),
        )
        .await
        .expect("the review turn runs");
    (fixture, id)
}

/// A model-created Local goal with caller-supplied criteria, driven through
/// `goal.create -> fs.write -> goal.update(submit_review) -> independent -> judge_observation
/// -> fold` in two real ordinary turns.
async fn review_local_goal_with_criteria(
    label: &str,
    objective: &str,
    criteria: Value,
    judge_answer: &str,
) -> (Fixture, String) {
    let mut fixture = Fixture::new(
        &format!("{label}-create"),
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.create".into(),
                arguments: json!({
                    "objective": objective,
                    "basis": objective,
                    "criteria": criteria,
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("ok"),
        ]),
    );
    fixture
        .harness
        .run_once(
            fixture.identity.clone(),
            "submission:create",
            &json!({"text": objective}),
            fixture.control(),
        )
        .await
        .expect("the creating turn runs");
    let id = fixture
        .harness
        .store()
        .goal_list(10)
        .expect("goals list")
        .into_iter()
        .next()
        .expect("the goal was created")
        .goal_id;
    let writer = fixture.workspace.join("report.txt");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({"path": writer, "content": "report content"}),
            delay_ms: None,
        }]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "goal.update".into(),
            arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("PRODUCER-PRIVATE-ANSWER"),
        ScriptedTurn::text(judge_answer),
    ]);
    fixture = fixture.with_provider(Arc::new(ScriptedProvider::new(script)));
    fixture
        .harness
        .run_once(
            fixture.identity.clone().with_turn("turn:review"),
            "submission:review",
            &json!({"text": "finish the goal"}),
            fixture.control(),
        )
        .await
        .expect("the review turn runs");
    (fixture, id)
}

/// One SSE body for a reviewer answer, in the shape the OpenAI protocol's stream requires.
fn reviewer_stream(answer: &str) -> String {
    let answer = serde_json::json!({
        "verdict": answer,
        "evidence": "the material was read in full",
    })
    .to_string();
    format!(
        "data: {}\n\ndata: {}\n\ndata: [DONE]\n\n",
        serde_json::json!({"choices":[{"index":0,"delta":{"content":answer}}]}),
        serde_json::json!({"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}),
    )
}

// ---------------------------------------------------------------------------
// The reviewer endpoint fixture
// ---------------------------------------------------------------------------
//
// Every reviewer fake in this file is one `ReviewerEndpoint`: one loopback `TcpListener`, one
// accept loop, one request reader, one deadline set, one explicit stop and one bounded join. A
// test that needs different behaviour supplies a different `Answer`, never a second socket loop.

/// How long an endpoint waits for a connection before it stops listening.
///
/// Every test's own wait is shorter, so this only fires for an endpoint nobody ever contacted; it
/// is a backstop, so a reviewer fake can never park a thread for the whole test run.
const ENDPOINT_ACCEPT: std::time::Duration = std::time::Duration::from_secs(300);
/// How long one request may take once its connection is accepted.
const ENDPOINT_READ: std::time::Duration = std::time::Duration::from_secs(30);
/// How long a held connection stays open when the peer says nothing.
const ENDPOINT_HOLD: std::time::Duration = std::time::Duration::from_secs(120);
/// One socket read's worth: long enough not to spin, short enough to notice a stop.
const ENDPOINT_POLL: std::time::Duration = std::time::Duration::from_millis(100);
/// How long a stopped endpoint's threads may take to come back before the fixture fails.
const ENDPOINT_JOIN: std::time::Duration = std::time::Duration::from_secs(5);

/// The deadlines one endpoint runs under. Only the fixture's own failure tests shorten them;
/// every other test uses the defaults above.
#[derive(Clone, Copy)]
struct EndpointOptions {
    accept: std::time::Duration,
    read: std::time::Duration,
    hold: std::time::Duration,
}

impl Default for EndpointOptions {
    fn default() -> EndpointOptions {
        EndpointOptions {
            accept: ENDPOINT_ACCEPT,
            read: ENDPOINT_READ,
            hold: ENDPOINT_HOLD,
        }
    }
}

/// What one endpoint did, in order.
///
/// A test consumes the events it needs; anything it leaves unread is drained by
/// [`ReviewerEndpoint::close`], which fails on a `Failed` — a request the fixture could not read
/// is a broken premise for the test standing on it, never a passing run.
enum EndpointEvent {
    /// A complete request was read: the bytes as they arrived on the wire.
    Request(Vec<u8>),
    /// A controlled endpoint needs the verdict for request `index`.
    Verdict(usize, std::sync::mpsc::Sender<String>),
    /// The accept deadline passed and nobody had connected.
    NoRequest,
    /// An accepted connection's request could not be read before its deadline.
    Failed(String),
}

/// Runs on the raw bytes of a request the endpoint has read, before the endpoint answers it.
type RequestHook = Box<dyn Fn(&[u8]) + Send + Sync>;

/// What the endpoint does with a request it has read.
enum Answer {
    /// Write this SSE body.
    Text(String),
    /// Run the hook on the request, then write this SSE body.
    After(String, RequestHook),
    /// Never answer: hold the connection until the peer closes it, the test stops the endpoint,
    /// or the hold deadline passes.
    Hold,
    /// Ask the test for the verdict, in arrival order.
    Controlled,
}

/// Reads one whole HTTP request off a socket: headers, then exactly `Content-Length` bytes.
///
/// Every wait is bounded by `deadline` and by `halt`: a peer that connects and then says nothing,
/// sends half a request, or closes early produces an `Err` naming what never arrived, instead of
/// parking the endpoint thread — and every later join on it — forever.
fn read_http_request(
    stream: &mut std::net::TcpStream,
    deadline: std::time::Instant,
    halt: &AtomicBool,
) -> Result<Vec<u8>, String> {
    let mut request = Vec::new();
    let mut chunk = [0u8; 4096];
    let header_end = loop {
        let count = read_chunk(
            stream,
            &mut chunk,
            deadline,
            halt,
            "the reviewer request never arrived",
        )?;
        if count == 0 {
            return Err("the connection closed before the reviewer request arrived".into());
        }
        request.extend_from_slice(&chunk[..count]);
        if let Some(position) = request.windows(4).position(|window| window == b"\r\n\r\n") {
            break position + 4;
        }
    };
    let headers = String::from_utf8_lossy(&request[..header_end]).into_owned();
    let content_length = headers
        .lines()
        .find_map(|line| {
            line.to_ascii_lowercase()
                .strip_prefix("content-length:")
                .and_then(|value| value.trim().parse::<usize>().ok())
        })
        .unwrap_or(0);
    while request.len() < header_end + content_length {
        let count = read_chunk(
            stream,
            &mut chunk,
            deadline,
            halt,
            "the reviewer request body never completed",
        )?;
        if count == 0 {
            return Err("the connection closed before the reviewer request body completed".into());
        }
        request.extend_from_slice(&chunk[..count]);
    }
    Ok(request)
}

/// One read, retried while the socket's own timeout fires, until the request's deadline passes.
fn read_chunk(
    stream: &mut std::net::TcpStream,
    chunk: &mut [u8],
    deadline: std::time::Instant,
    halt: &AtomicBool,
    incomplete: &str,
) -> Result<usize, String> {
    use std::io::Read;
    loop {
        match stream.read(chunk) {
            Ok(count) => return Ok(count),
            Err(error)
                if matches!(
                    error.kind(),
                    std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                ) =>
            {
                if halt.load(Ordering::SeqCst) {
                    return Err(format!("{incomplete}: the endpoint was stopped first"));
                }
                if std::time::Instant::now() >= deadline {
                    return Err(incomplete.to_string());
                }
            }
            Err(error) => return Err(format!("read the reviewer request: {error}")),
        }
    }
}

/// Writes one SSE answer and closes the connection: the shape the OpenAI protocol's stream uses.
fn write_sse(stream: &mut std::net::TcpStream, body: &str) {
    use std::io::Write;
    let _ = stream.write_all(
        format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n{body}"
        )
        .as_bytes(),
    );
    let _ = stream.flush();
}

/// Keeps a connection open without answering, until the peer closes it, the endpoint is stopped,
/// or the hold deadline passes.
fn hold(mut stream: std::net::TcpStream, halt: &AtomicBool, limit: std::time::Duration) {
    use std::io::Read;
    let deadline = std::time::Instant::now() + limit;
    let mut sink = [0u8; 256];
    loop {
        match stream.read(&mut sink) {
            Ok(0) => return,
            Ok(_) => {}
            Err(error)
                if matches!(
                    error.kind(),
                    std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                ) => {}
            Err(_) => return,
        }
        if halt.load(Ordering::SeqCst) || std::time::Instant::now() >= deadline {
            return;
        }
    }
}

/// The one reviewer endpoint every test in this file is built from.
///
/// The endpoint is a plain `TcpListener` on loopback, so the reviewer call this test proves is a
/// real HTTP request over a real socket — no provider stub stands in for it. Every wait is
/// bounded: a peer that connects and says nothing, sends half a request, or never connects at all
/// fails the fixture by name rather than parking a thread — and every later join on it — forever.
///
/// Dropping the endpoint stops the accept loop and its handlers; [`Self::close`] is the same stop
/// with a broken fixture reported to the test's own stack.
struct ReviewerEndpoint {
    endpoint: String,
    address: std::net::SocketAddr,
    /// How many complete requests have been read: a non-blocking view of the event stream.
    count: Arc<AtomicUsize>,
    events: std::sync::mpsc::Receiver<EndpointEvent>,
    halt: Arc<AtomicBool>,
    thread: Option<std::thread::JoinHandle<()>>,
}

impl ReviewerEndpoint {
    /// An endpoint that answers every request with `answer`.
    fn answering(answer: &str) -> ReviewerEndpoint {
        ReviewerEndpoint::start(
            Answer::Text(reviewer_stream(answer)),
            EndpointOptions::default(),
        )
    }

    /// An endpoint that runs `hook` on each request it has read, then answers it: the concurrent
    /// writer a verdict about those bytes must not vouch for.
    fn answering_after(
        answer: &str,
        hook: impl Fn(&[u8]) + Send + Sync + 'static,
    ) -> ReviewerEndpoint {
        let hook: RequestHook = Box::new(hook);
        ReviewerEndpoint::start(
            Answer::After(reviewer_stream(answer), hook),
            EndpointOptions::default(),
        )
    }

    /// An endpoint that never answers: every connection is held until the peer closes it, the
    /// endpoint is stopped, or the hold deadline passes.
    fn holding() -> ReviewerEndpoint {
        ReviewerEndpoint::start(Answer::Hold, EndpointOptions::default())
    }

    /// An endpoint that asks the test for a verdict per request, in arrival order.
    fn controlled() -> ReviewerEndpoint {
        ReviewerEndpoint::start(Answer::Controlled, EndpointOptions::default())
    }

    /// The same endpoint with short deadlines: what the tests that prove the fixture's own
    /// failures are bounded need to see a deadline fire inside one test.
    fn answering_with(answer: &str, options: EndpointOptions) -> ReviewerEndpoint {
        ReviewerEndpoint::start(Answer::Text(reviewer_stream(answer)), options)
    }

    fn start(answer: Answer, options: EndpointOptions) -> ReviewerEndpoint {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("reviewer endpoint");
        listener
            .set_nonblocking(true)
            .expect("a non-blocking listener can be polled with a deadline");
        let address = listener.local_addr().expect("the endpoint's address");
        let count = Arc::new(AtomicUsize::new(0));
        let halt = Arc::new(AtomicBool::new(false));
        let (events, events_rx) = std::sync::mpsc::channel();
        let thread = {
            let count = Arc::clone(&count);
            let halt = Arc::clone(&halt);
            std::thread::spawn(move || accept_loop(listener, answer, options, halt, count, events))
        };
        ReviewerEndpoint {
            endpoint: format!("http://{address}/v1"),
            address,
            count,
            events: events_rx,
            halt,
            thread: Some(thread),
        }
    }

    /// The base URL a reviewer configuration points at.
    fn url(&self) -> &str {
        &self.endpoint
    }

    /// The socket the fixture's own tests connect to directly.
    fn address(&self) -> std::net::SocketAddr {
        self.address
    }

    /// How many complete requests the endpoint has read.
    fn served(&self) -> usize {
        self.count.load(Ordering::SeqCst)
    }

    /// Waits (bounded) for the next complete request, and returns the bytes as they arrived.
    fn next_request(&self, limit: std::time::Duration) -> Vec<u8> {
        let deadline = std::time::Instant::now() + limit;
        loop {
            match self.next_event(deadline) {
                Some(EndpointEvent::Request(request)) => return request,
                Some(EndpointEvent::Failed(reason)) => {
                    panic!("the reviewer endpoint failed: {reason}")
                }
                Some(_) => {}
                None => panic!("no reviewer request arrived within {limit:?}"),
            }
        }
    }

    /// Waits (bounded) for the next controlled request: its index and the sender the test answers
    /// through.
    fn next_verdict(&self, limit: std::time::Duration) -> (usize, std::sync::mpsc::Sender<String>) {
        let deadline = std::time::Instant::now() + limit;
        loop {
            match self.next_event(deadline) {
                Some(EndpointEvent::Verdict(index, verdict)) => return (index, verdict),
                Some(EndpointEvent::Failed(reason)) => {
                    panic!("the reviewer endpoint failed: {reason}")
                }
                Some(_) => {}
                None => panic!("no controlled reviewer request arrived within {limit:?}"),
            }
        }
    }

    /// Waits (bounded) for the endpoint's own accept deadline: the one case in which nobody ever
    /// connected. `false` means the endpoint stopped for another reason first.
    fn wait_accept_deadline(&mut self, limit: std::time::Duration) -> bool {
        let deadline = std::time::Instant::now() + limit;
        loop {
            match self.next_event(deadline) {
                Some(EndpointEvent::NoRequest) => return true,
                Some(EndpointEvent::Failed(reason)) => {
                    panic!("the reviewer endpoint failed: {reason}")
                }
                Some(_) => {}
                None => return false,
            }
        }
    }

    /// Waits (bounded) for the endpoint to report a request it could not read.
    fn wait_failure(&mut self, limit: std::time::Duration) -> Option<String> {
        let deadline = std::time::Instant::now() + limit;
        loop {
            match self.next_event(deadline) {
                Some(EndpointEvent::Failed(reason)) => return Some(reason),
                Some(_) => {}
                None => return None,
            }
        }
    }

    fn next_event(&self, deadline: std::time::Instant) -> Option<EndpointEvent> {
        let remaining = deadline.saturating_duration_since(std::time::Instant::now());
        self.events.recv_timeout(remaining).ok()
    }

    /// Stops the endpoint, joins its thread within `limit`, and fails the test on any request the
    /// endpoint could not read.
    fn close(&mut self, limit: std::time::Duration) {
        self.halt.store(true, Ordering::SeqCst);
        if let Some(thread) = self.thread.take() {
            join_bounded(thread, "reviewer endpoint", limit);
        }
        while let Ok(event) = self.events.try_recv() {
            if let EndpointEvent::Failed(reason) = event {
                panic!("the reviewer endpoint failed: {reason}");
            }
        }
    }
}

impl Drop for ReviewerEndpoint {
    fn drop(&mut self) {
        self.halt.store(true, Ordering::SeqCst);
        let Some(thread) = self.thread.take() else {
            return;
        };
        // A test that is already failing must not abort the process with a second panic; the
        // explicit `close` is what reports a stuck or broken fixture. This still stops the
        // threads, so nothing outlives the test.
        let (done, done_rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let _ = done.send(thread.join());
        });
        let _ = done_rx.recv_timeout(ENDPOINT_JOIN);
    }
}

/// Accepts connections until the endpoint is stopped or its accept deadline passes, handing each
/// one to its own bounded handler.
fn accept_loop(
    listener: std::net::TcpListener,
    answer: Answer,
    options: EndpointOptions,
    halt: Arc<AtomicBool>,
    count: Arc<AtomicUsize>,
    events: std::sync::mpsc::Sender<EndpointEvent>,
) {
    let deadline = std::time::Instant::now() + options.accept;
    let answer = Arc::new(answer);
    let mut handlers = Vec::new();
    let mut accepted = 0usize;
    loop {
        if halt.load(Ordering::SeqCst) {
            break;
        }
        match listener.accept() {
            Ok((stream, _)) => {
                let index = accepted;
                accepted += 1;
                let answer = Arc::clone(&answer);
                let halt = Arc::clone(&halt);
                let count = Arc::clone(&count);
                let events = events.clone();
                handlers.push(std::thread::spawn(move || {
                    serve_one(stream, index, &answer, options, &halt, &count, &events)
                }));
            }
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                if std::time::Instant::now() >= deadline {
                    let _ = events.send(EndpointEvent::NoRequest);
                    break;
                }
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
            Err(error) => {
                let _ = events.send(EndpointEvent::Failed(format!(
                    "the reviewer endpoint could not accept: {error}"
                )));
                break;
            }
        }
    }
    for handler in handlers {
        let _ = handler.join();
    }
}

/// Reads one request off `stream` and applies the endpoint's answer to it.
///
/// A peer that goes quiet is a recorded failure, never a parked thread: the read has its own
/// deadline, and every later wait stops when the endpoint is told to.
fn serve_one(
    mut stream: std::net::TcpStream,
    index: usize,
    answer: &Answer,
    options: EndpointOptions,
    halt: &AtomicBool,
    count: &AtomicUsize,
    events: &std::sync::mpsc::Sender<EndpointEvent>,
) {
    // An accepted socket may inherit the listener's non-blocking mode; the read timeout is what
    // bounds this handler, so make it blocking first.
    let _ = stream.set_nonblocking(false);
    let _ = stream.set_read_timeout(Some(ENDPOINT_POLL));
    let _ = stream.set_write_timeout(Some(ENDPOINT_POLL));
    let request =
        match read_http_request(&mut stream, std::time::Instant::now() + options.read, halt) {
            Ok(request) => request,
            Err(reason) => {
                let _ = events.send(EndpointEvent::Failed(reason));
                return;
            }
        };
    count.fetch_add(1, Ordering::SeqCst);
    let _ = events.send(EndpointEvent::Request(request.clone()));
    match answer {
        Answer::Text(body) => write_sse(&mut stream, body),
        Answer::After(body, hook) => {
            hook(&request);
            write_sse(&mut stream, body);
        }
        Answer::Hold => hold(stream, halt, options.hold),
        Answer::Controlled => {
            let (verdict, verdict_rx) = std::sync::mpsc::channel();
            if events.send(EndpointEvent::Verdict(index, verdict)).is_err() {
                return;
            }
            // A dropped answer sender means the test abandoned this request: there is nothing to
            // answer, and nothing to report.
            if let Ok(verdict) = verdict_rx.recv_timeout(options.hold) {
                write_sse(&mut stream, &reviewer_stream(&verdict));
            }
        }
    }
}

/// The fixture's own bound: an endpoint nobody contacts gives up on its accept deadline instead
/// of listening forever.
///
/// The deadlines are the ones [`EndpointOptions`] lets a test shrink, so the fixture's own
/// failure is observed inside one test. No connection is made: the assertion is that the
/// endpoint returns by itself, not that the test stopped it.
#[test]
fn an_endpoint_nobody_contacts_gives_up_on_its_accept_deadline() {
    let mut reviewer = ReviewerEndpoint::answering_with("DONE", short_endpoint_options());
    assert!(
        reviewer.wait_accept_deadline(std::time::Duration::from_secs(5)),
        "the endpoint must give up on its own accept deadline instead of listening forever"
    );
    reviewer.close(std::time::Duration::from_secs(5));
    assert_eq!(reviewer.served(), 0);
}

/// A peer that connects and then says nothing fails the fixture on its read deadline: the
/// bounded exit the old blocking `accept`/`read` did not have.
#[test]
fn an_endpoint_whose_peer_never_sends_a_request_fails_bounded() {
    let mut reviewer = ReviewerEndpoint::answering_with("DONE", short_endpoint_options());
    let peer = std::net::TcpStream::connect(reviewer.address()).expect("the peer connects");
    let reason = reviewer
        .wait_failure(std::time::Duration::from_secs(5))
        .expect("a connection that never sent a request is a fixture failure");
    assert!(
        reason.contains("the reviewer request never arrived"),
        "the failure names what never arrived: {reason}"
    );
    drop(peer);
    reviewer.close(std::time::Duration::from_secs(5));
}

/// A peer that sends headers and then only part of the body fails the fixture the same way: the
/// body wait has its own deadline instead of trusting the peer to finish.
#[test]
fn an_endpoint_whose_peer_sends_half_a_request_fails_bounded() {
    use std::io::Write;
    let mut reviewer = ReviewerEndpoint::answering_with("DONE", short_endpoint_options());
    let mut peer = std::net::TcpStream::connect(reviewer.address()).expect("the peer connects");
    write!(
        peer,
        "POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 64\r\n\r\npartial"
    )
    .expect("the half request is written");
    peer.flush().expect("the half request is flushed");
    let reason = reviewer
        .wait_failure(std::time::Duration::from_secs(5))
        .expect("a request body that never completed is a fixture failure");
    assert!(
        reason.contains("the reviewer request body never completed"),
        "the failure names the body it never finished: {reason}"
    );
    drop(peer);
    reviewer.close(std::time::Duration::from_secs(5));
}

/// Deadlines short enough for the fixture's own failures to be observed inside one test.
fn short_endpoint_options() -> EndpointOptions {
    EndpointOptions {
        accept: std::time::Duration::from_millis(150),
        read: std::time::Duration::from_millis(150),
        hold: std::time::Duration::from_millis(150),
    }
}

/// Joins a thread with a deadline, so a socket nobody closed fails the test instead of hanging
/// it.
///
/// The endpoint threads hold connections owned by children; a kept (detached) child may never
/// close its own, and `JoinHandle::join` has no timeout. This turns "the fixture's thread is
/// still waiting" into a failing assertion that names it.
fn join_bounded<T>(handle: std::thread::JoinHandle<T>, label: &str, limit: std::time::Duration)
where
    T: Send + 'static,
{
    let (done, done_rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let _ = done.send(handle.join());
    });
    match done_rx.recv_timeout(limit) {
        Ok(Ok(_)) => {}
        Ok(Err(payload)) => std::panic::resume_unwind(payload),
        Err(_) => panic!(
            "{label}: the endpoint thread did not finish within {limit:?}; the test refuses to \
             hang on a socket nobody closed"
        ),
    }
}

/// A goal the *host* creates with `judge=evaluator`, ready to be run.
///
/// The judge is the person's choice, and the client-facing creation surface is the one that
/// carries it: the model's `goal.create` has no judge field and stays on the compatibility
/// default. The goal is submitted through the bound `goal.update`, exactly what the production
/// continuation offers, so the turn under review is a goal attempt rather than a synthetic one.
///
/// `rubric_readable` is false for the case where the criterion's rubric bytes are not in the
/// store: the reviewer could not be shown the standard it is asked to judge by.
fn evaluator_goal(
    label: &str,
    reviewer_endpoint: Option<&str>,
    rubric_readable: bool,
) -> impl std::future::Future<Output = (Fixture, String)> {
    const GOAL_ID: &str = "goal:evaluator-child";
    let label = label.to_string();
    let reviewer_endpoint = reviewer_endpoint.map(str::to_string);
    async move {
        let rubric = b"The report must state what was delivered and why.";
        let digest = if rubric_readable {
            sha256_digest(rubric)
        } else {
            sha256_digest(b"bytes no goal ever stored")
        };
        let mut fixture = Fixture::new(&label, Script::new(vec![]));
        let writer = fixture.workspace.join("report.txt");
        fixture = fixture.with_provider(Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".into(),
                arguments: serde_json::json!({"path": writer, "content": "report content"}),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: serde_json::json!({"goalId": GOAL_ID, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            // The producer's answer. It is the canary the reviewer must never see.
            ScriptedTurn::text("PRODUCER-PRIVATE-ANSWER"),
        ]))));
        if let Some(endpoint) = reviewer_endpoint.as_deref() {
            configure_reviewer(&fixture, endpoint);
        }
        if rubric_readable {
            let blob = fixture
                .harness
                .store()
                .put_blob(rubric)
                .expect("the rubric is durable");
            assert_eq!(blob.digest, digest);
        }
        let port = pet_harness::goals::HarnessGoalPort::new(
            fixture.harness.store().clone(),
            "workspace:evaluator-e2e",
            "config:workspace:evaluator-e2e",
        );
        let created = pet_rpc::GoalPort::create(
            &port,
            &serde_json::json!({
                "objective": "Deliver an approved report",
                "acceptance": {
                    "mode": "all",
                    "judge": "evaluator",
                    "criteria": [
                        artifact_criterion("file", "report.txt"),
                        rubric_criterion("quality", &format!("blob:{digest}"), &digest),
                    ],
                },
                "confirmedBy": "user_clicked_continue_until_done",
                "mutationId": format!("create:{label}"),
                "goalId": GOAL_ID,
                // One work turn, and no second one when the verdict is not DONE: a goal that
                // kept buying turns on a red verdict would run past the script.
                "budget": {"maxContinuations": 1},
                "identity": fixture.identity.to_value(),
            }),
        )
        .expect("the host creates the evaluator goal");
        assert_eq!(created["accepted"], true, "{created}");
        (fixture, GOAL_ID.to_string())
    }
}

fn configure_reviewer(fixture: &Fixture, base_url: &str) {
    let connection = "conn:evaluator-review";
    let key_name = pet_harness::provider_factory::credential_env_name(connection);
    std::env::set_var(&key_name, "reviewer-test-key");
    let document = json!({
        "connections": [{
            "connectionId": connection,
            "label": "reviewer",
            "protocol": "openai_chat",
            "baseUrl": base_url,
            "credentialRef": "reviewer-test",
            "models": [{"id":"reviewer-model", "facts": {
                "contextWindow":{"value":32768,"source":"user"},
                "maxOutputTokens":{"value":4096,"source":"user"},
                "toolCalling": {"state": "supported", "source": "user"}
            }}]
        }],
        "assistantModelRef":{"connectionId":connection,"modelId":"reviewer-model"},
        "sessionModelRefs":{},
        "fishSchool":{"enabled":true,"roles":[{
            "roleId":"reviewer","name":"Reviewer","kind":"reviewer",
            "modelRef":{"connectionId":connection,"modelId":"reviewer-model"},
            "enabled":true,"instructions":"review independently"
        }]}
    });
    let config = ConfigService::new(fixture.harness.store().clone());
    let current = config.get(ConfigService::CONNECTIONS).expect("read config");
    let reply = config
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.into(),
                expected_revision: current.map(|row| row.revision),
                patch: document,
                mutation_id: format!(
                    "mutation:evaluator-review-{}",
                    pet_kernel::time::now_epoch_millis()
                ),
            },
            &LiveState::idle(),
        )
        .expect("save reviewer config");
    assert!(matches!(reply, PatchReply::Committed(_)));
}

fn goal_status(fixture: &Fixture, id: &str) -> Value {
    fixture
        .harness
        .store()
        .goal_read(id)
        .expect("the goal reads")
        .expect("the goal exists")
        .document
}

#[tokio::test(flavor = "multi_thread")]
async fn a_review_submission_completes_only_on_an_evaluator_pass() {
    for (label, answer, expected) in [
        ("e2e-pass", PASS, "completed"),
        ("e2e-fail", FAIL, "active"),
        ("e2e-unknown", UNKNOWN, "active"),
    ] {
        let (fixture, id) = review_goal(label, answer).await;
        let card = goal_status(&fixture, &id);
        assert_eq!(
            card["acceptance"]["judge"], "local",
            "{label}: a goal that names no judge keeps the local default"
        );
        assert_eq!(card["status"], expected, "{label}: {card}");

        let review_identity = fixture.identity.clone().with_turn("turn:review");
        // `read_all_events` includes an event before the store's publisher marks it visible;
        // `append_events` already committed it durably, which is what this record is.
        let verdicts: Vec<_> = fixture
            .harness
            .store()
            .read_all_events(&review_identity.session_id, &review_identity.branch_id)
            .expect("events read")
            .into_iter()
            .filter(|event| {
                event.category == Category::Branch
                    && event.identity.turn_id.as_deref() == Some("turn:review")
                    && event.payload["kind"] == "evaluator_verdict"
            })
            .collect();
        assert_eq!(verdicts.len(), 1, "{label}: one verdict per review");
        let payload = &verdicts[0].payload;
        assert_eq!(payload["goalId"], id);
        assert_eq!(payload["goalRevision"], card["revision"]);
        assert_eq!(payload["verdict"], expected_verdict(answer));
        assert_eq!(payload["parentTurnId"], "turn:review");
        let record: Value = serde_json::from_slice(
            &fixture
                .harness
                .store()
                .get_blob(payload["evidenceDigest"].as_str().unwrap())
                .expect("the record is durable"),
        )
        .expect("the record is JSON");
        assert_eq!(record["verdict"], expected_verdict(answer));
        assert_eq!(record["judge"]["toolsOffered"], 0);
        assert_eq!(record["judge"]["messageCount"], 1);
        assert_eq!(record["judge"]["conversationContext"], false);

        // The producer's answer is not part of what the judge was asked.
        let asked = fixture
            .provider
            .last_request()
            .expect("the judge was asked");
        assert_eq!(asked.messages.len(), 1, "{label}");
        assert!(asked.tools.is_empty(), "{label}");
        let prompt = &asked.messages[0].text;
        assert!(
            !prompt.contains("PRODUCER-PRIVATE-ANSWER"),
            "{label}: the producer's answer reached the judge"
        );
        assert!(
            prompt.contains("report content"),
            "{label}: the deliverable did not reach the judge"
        );
    }
}

/// A Local goal's review verdict covers the whole goal objective, not only its rubric
/// criteria. A confirmed goal-level required gap or missing evidence must block completion
/// through the real submit-review fold and through `covered_on_resume`; optional advice and
/// out-of-scope notes leave the existing completion path alone.
#[tokio::test(flavor = "multi_thread")]
async fn local_goal_required_coverage_gap_and_missing_evidence_never_complete() {
    let objective = "Deliver section A and section B";
    let cases = [
        (
            "local-required-gap",
            r#"{"verdict":"pass","reason":"A is delivered","findings":[{"criterionId":"goal","coverage":"required_gap","message":"section B was not delivered"}]}"#,
            EvaluatorVerdict::Fail,
            GoalStatus::Active,
            true,
            Some("required goal coverage gap"),
        ),
        (
            "local-missing-evidence",
            r#"{"verdict":"pass","reason":"A is delivered","findings":[{"criterionId":"goal","coverage":"missing_evidence","message":"section B has no evidence"}]}"#,
            EvaluatorVerdict::Unknown,
            GoalStatus::Active,
            true,
            Some("required evidence missing"),
        ),
        (
            "local-optional-suggestion",
            r#"{"verdict":"pass","reason":"all required requirements are covered","findings":[{"criterionId":"goal","coverage":"optional_suggestion","message":"could add a summary table"}]}"#,
            EvaluatorVerdict::Pass,
            GoalStatus::Completed,
            false,
            None,
        ),
        (
            "local-out-of-scope",
            r#"{"verdict":"pass","reason":"all required requirements are covered","findings":[{"criterionId":"goal","coverage":"out_of_scope","message":"an extra appendix is outside the goal"}]}"#,
            EvaluatorVerdict::Pass,
            GoalStatus::Completed,
            false,
            None,
        ),
    ];
    for (label, answer, expected_verdict, expected_status, blocked, expected_reason) in cases {
        let (fixture, id) = review_local_goal_with_criteria(
            label,
            objective,
            json!([artifact_criterion("file", "report.txt")]),
            answer,
        )
        .await;
        let service = pet_harness::goals::GoalService::new(fixture.harness.store().clone());
        let (_, goal) = service
            .read(&id)
            .expect("goal read")
            .expect("the goal is stored");
        assert_eq!(
            goal.status, expected_status,
            "{label}: the folded goal status: {} ({:?})",
            goal.next_action, goal.last_review
        );
        assert_eq!(
            goal.last_review.as_ref().map(|review| review.verdict),
            Some(expected_verdict),
            "{label}: the verdict is durable with the goal"
        );
        let digest = goal
            .evidence
            .iter()
            .find(|item| item.criterion_id == "file")
            .map(|item| item.workspace_digest.clone())
            .expect("artifact evidence names the judged tree");
        assert_eq!(
            goal.covered_on_resume(&fixture.workspace, &digest),
            !blocked,
            "{label}: resume must not bypass an effective whole-goal coverage verdict"
        );
        if let Some(expected_reason) = expected_reason {
            assert!(
                goal.next_action.contains(expected_reason),
                "{label}: the next action names the gap: {}",
                goal.next_action
            );
        } else {
            assert!(
                !goal.next_action.contains("required goal coverage gap")
                    && !goal.next_action.contains("required evidence missing"),
                "{label}: optional advice must not drive rework: {}",
                goal.next_action
            );
        }
    }
}

/// Runs one ordinary work turn that writes the report without calling `submit_review`, then
/// folds the finished turn through `evaluate_turn` -> `judge_observation` -> `fold` with no
/// `ReviewRequest`. The write belongs to the turn's own ToolCall/ToolResult records, so the
/// artifact evidence is ordinary production evidence.
async fn unreviewed_work_turn(
    mut fixture: Fixture,
    id: &str,
    turn_id: &str,
    content: &str,
) -> (Fixture, GoalRecord) {
    let writer = fixture.workspace.join("report.txt");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({"path": writer, "content": content}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("rewrote the report without submit_review"),
    ]);
    fixture = fixture.with_provider(Arc::new(ScriptedProvider::new(script)));
    fixture
        .harness
        .run_once(
            fixture.identity.clone().with_turn(turn_id),
            &format!("submission:{}", turn_id.trim_start_matches("turn:")),
            &json!({"text": "keep working on the goal"}),
            fixture.control(),
        )
        .await
        .expect("the unreviewed ordinary turn runs");
    let service = fixture.harness.goal_service();
    let (_, before) = service.read(id).expect("read").expect("goal");
    let state = service
        .workspace_state(&fixture.workspace)
        .expect("workspace state");
    let observation = TurnObservation {
        turn_id: turn_id.into(),
        attempt: before.consumed_turns.len() as u64 + 1,
        workspace_digest: state.digest.clone(),
        content_digest: state.content_digest.clone(),
        action_digest: sha256_digest(format!("answer:{turn_id}").as_bytes()),
        artifact_digest: state.digest.clone(),
        new_facts_digest: sha256_digest(format!("facts:{turn_id}").as_bytes()),
        work_requests: 0,
        active_ms: 1,
        waiting_user: false,
        blocked: false,
        model_done: false,
        evidence: vec![],
    };
    let identity = fixture.identity.clone().with_turn(turn_id);
    let goal = service
        .evaluate_turn(id, observation, &fixture.workspace, &identity)
        .await
        .expect("the unreviewed work turn folds");
    (fixture, goal)
}

/// A manual attestation cannot close a Local goal whose effective review found a whole-goal
/// required gap, even after an unreviewed turn retired `last_review`, and does not make a
/// manual-only goal bypass the existing attestation contract.
#[tokio::test(flavor = "multi_thread")]
async fn manual_attestation_cannot_bypass_an_effective_whole_goal_coverage_gap() {
    let objective = "Deliver section A and section B";
    let answer = r#"{"verdict":"pass","reason":"A is delivered","findings":[{"criterionId":"goal","coverage":"required_gap","message":"section B was not delivered"}]}"#;
    let (fixture, id) = review_local_goal_with_criteria(
        "local-manual-gap",
        objective,
        json!([
            artifact_criterion("file", "report.txt"),
            manual_criterion("sign-off")
        ]),
        answer,
    )
    .await;
    let service = pet_harness::goals::GoalService::new(fixture.harness.store().clone());
    let (_, after_first) = service
        .read(&id)
        .expect("goal read")
        .expect("the goal is stored");
    assert_ne!(after_first.status, GoalStatus::Completed);
    let (row_version, mut waiting) = service
        .read(&id)
        .expect("goal read")
        .expect("the goal is stored");
    waiting.resume().expect("the goal resumes for another turn");
    service
        .save(waiting, Some(row_version), "test:resume-before-unreviewed")
        .expect("resume saved");
    let (fixture, after_unreviewed) =
        unreviewed_work_turn(fixture, &id, "turn:manual-unreviewed", "report content v2").await;
    assert_ne!(after_unreviewed.status, GoalStatus::Completed);
    assert!(
        after_unreviewed.last_review.is_none(),
        "the unreviewed turn retires the old verdict without clearing the obligation"
    );
    assert!(after_unreviewed.review_coverage_required());
    let (revision, before) = service
        .read(&id)
        .expect("goal read")
        .expect("the goal is stored");
    let judged = before
        .evidence
        .iter()
        .find(|item| item.criterion_id == "sign-off")
        .expect("the unreviewed turn recorded the manual criterion state");
    let attested = service
        .attest_manual(
            &id,
            revision,
            "sign-off",
            &judged.workspace_digest,
            judged.attempt,
            "mutation:local-manual-gap",
        )
        .expect("the attestation is recorded");
    assert_ne!(
        attested.status,
        GoalStatus::Completed,
        "a user's manual attestation cannot close a required goal coverage gap: {}",
        attested.next_action
    );
    assert!(
        attested
            .next_action
            .contains("independent evaluator has not accepted"),
        "the card names the coverage verdict that blocks completion: {}",
        attested.next_action
    );
    assert!(
        !attested.covered_on_resume(&fixture.workspace, &judged.workspace_digest),
        "resume must not complete after the refused attestation"
    );
}

/// The Local coverage obligation outlives the turn that discovered it: an unreviewed rewrite
/// cannot complete or clear it, an automatic continuation re-runs the Local judge, and a later
/// review pass after adding B completes normally.
#[tokio::test(flavor = "multi_thread")]
async fn local_coverage_obligation_survives_unreviewed_turns_until_a_passing_review() {
    let objective = "Deliver section A and section B";
    let cases = [
        (
            "obligation-required-gap",
            r#"{"verdict":"pass","reason":"A is delivered","findings":[{"criterionId":"goal","coverage":"required_gap","message":"section B was not delivered"}]}"#,
            EvaluatorVerdict::Fail,
        ),
        (
            "obligation-missing-evidence",
            r#"{"verdict":"pass","reason":"A is delivered","findings":[{"criterionId":"goal","coverage":"missing_evidence","message":"section B has no evidence"}]}"#,
            EvaluatorVerdict::Unknown,
        ),
    ];
    for (label, answer, expected_verdict) in cases {
        let (fixture, id) = review_local_goal_with_criteria(
            label,
            objective,
            json!([artifact_criterion("file", "report.txt")]),
            answer,
        )
        .await;
        let service = fixture.harness.goal_service();
        let (_, first) = service
            .read(&id)
            .expect("goal read")
            .expect("the goal is stored");
        assert_ne!(first.status, GoalStatus::Completed);
        assert!(
            first.review_coverage_required(),
            "{label}: the first effective Local review establishes the obligation"
        );

        let (mut fixture, second) =
            unreviewed_work_turn(fixture, &id, "turn:unreviewed-second", "report content v2").await;
        assert_ne!(
            second.status,
            GoalStatus::Completed,
            "{label}: an unreviewed rewrite must not clear the coverage obligation: {}",
            second.next_action
        );
        assert!(
            second.last_review.is_none(),
            "{label}: review=None retires the old verdict"
        );
        assert!(
            second.review_coverage_required(),
            "{label}: the obligation persists without a current review"
        );
        let digest = second
            .evidence
            .iter()
            .find(|item| item.criterion_id == "file")
            .map(|item| item.workspace_digest.clone())
            .expect("artifact evidence names the judged tree");
        assert!(
            !second.covered_on_resume(&fixture.workspace, &digest),
            "{label}: resume must not complete an unresolved coverage obligation"
        );

        // Automatic continuation: rewrite A only and never submit_review. The Local judge must
        // still run and reject the same gap. One continuation of budget makes run_goal return
        // after that turn with the verdict on record.
        let (row_version, mut goal) = service
            .read(&id)
            .expect("goal read")
            .expect("the goal is stored");
        goal.budget.max_continuations = Some(goal.budget_spent.continuations + 1);
        goal.status = GoalStatus::Active;
        service
            .save(goal, Some(row_version), &format!("test:{label}:limit"))
            .expect("budget limit saved");
        let writer = fixture.workspace.join("report.txt");
        let script = Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".into(),
                arguments: json!({"path": writer, "content": "report content v3"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("rewrote section A again"),
            ScriptedTurn::text(answer),
        ]);
        fixture = fixture.with_provider(Arc::new(ScriptedProvider::new(script)));
        let third = fixture
            .harness
            .run_goal(&id, fixture.identity.clone(), CancelToken::new())
            .await
            .expect("the goal run returns");
        assert_ne!(
            third.status,
            GoalStatus::Completed,
            "{label}: automatic continuation cannot skip the Local re-review: {}",
            third.next_action
        );
        let third_review = third
            .last_review
            .as_ref()
            .expect("the automatic Local review landed");
        assert_eq!(third_review.verdict, expected_verdict, "{label}");
        assert!(
            third_review.coverage_judged,
            "{label}: the automatic Local review is an effective coverage review"
        );

        // Resume with one more continuation, add B, and let the automatic Local review pass.
        let (row_version, mut goal) = service
            .read(&id)
            .expect("goal read")
            .expect("the goal is stored");
        goal.budget.max_continuations = Some(goal.budget_spent.continuations + 1);
        goal.resume().expect("the goal resumes");
        service
            .save(goal, Some(row_version), &format!("test:{label}:resume"))
            .expect("resume saved");
        let pass_script = Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".into(),
                arguments: json!({"path": writer, "content": "section A and section B"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("added section B"),
            ScriptedTurn::text(PASS),
        ]);
        fixture = fixture.with_provider(Arc::new(ScriptedProvider::new(pass_script)));
        let completed = fixture
            .harness
            .run_goal(&id, fixture.identity.clone(), CancelToken::new())
            .await
            .expect("the goal run returns");
        assert_eq!(
            completed.status,
            GoalStatus::Completed,
            "{label}: a passing Local re-review after adding B completes the goal: {}",
            completed.next_action
        );
        assert_eq!(
            completed.last_review.as_ref().map(|review| review.verdict),
            Some(EvaluatorVerdict::Pass),
            "{label}"
        );
    }
}

/// A formal goal revision resets the coverage obligation; an unreviewed Local work turn under
/// the revised acceptance keeps the original Local completion contract.
#[tokio::test(flavor = "multi_thread")]
async fn formal_goal_revision_resets_the_local_coverage_obligation() {
    let answer = r#"{"verdict":"pass","reason":"A is delivered","findings":[{"criterionId":"goal","coverage":"required_gap","message":"section B was not delivered"}]}"#;
    let (fixture, id) = review_local_goal_with_criteria(
        "obligation-revision",
        "Deliver section A and section B",
        json!([artifact_criterion("file", "report.txt")]),
        answer,
    )
    .await;
    let service = fixture.harness.goal_service();
    let (row_version, goal) = service
        .read(&id)
        .expect("goal read")
        .expect("the goal is stored");
    assert!(goal.review_coverage_required());
    let updated = service
        .update_acceptance(
            &id,
            row_version,
            goal.acceptance.clone(),
            "mutation:formal-goal-revision",
        )
        .expect("the formal revision lands");
    assert_eq!(updated.revision, goal.revision + 1);
    assert!(
        !updated.review_coverage_required(),
        "a formal goal revision resets the coverage obligation"
    );
    let (row_version, mut resumed) = service
        .read(&id)
        .expect("goal read")
        .expect("the goal is stored");
    resumed.resume().expect("the revised goal resumes");
    service
        .save(resumed, Some(row_version), "mutation:resume-revised")
        .expect("resume saved");
    let (_, completed) = unreviewed_work_turn(
        fixture,
        &id,
        "turn:revised-unreviewed",
        "report content revised",
    )
    .await;
    assert_eq!(
        completed.status,
        GoalStatus::Completed,
        "the revised Local goal keeps its original unreviewed contract: {}",
        completed.next_action
    );
}

/// A passing exit-zero command check criterion used by the check-only coverage controls.
fn exit_zero_check_criterion(id: &str) -> Value {
    let command = if cfg!(windows) {
        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit 0"])
    } else {
        json!(["/bin/sh", "-c", "exit 0"])
    };
    json!({
        "id": id,
        "statement": "the gate holds",
        "required": true,
        "kind": "check",
        "independence": "machine",
        "evidence": {
            "command": command,
            "cwd": ".",
            "timeoutMs": 60000,
            "maxOutputBytes": 4096,
            "expectedExit": 0
        }
    })
}

/// Saves a Local check-only goal without model `goal.create` (which refuses check criteria),
/// optionally carrying prior evidence or an optional artifact, then runs one ordinary turn that
/// submits it for review while the Local evaluator answers UNKNOWN.
async fn review_check_only_local_goal(
    label: &str,
    criteria: Value,
    previous_evidence: bool,
) -> (Fixture, String) {
    let fixture = Fixture::new(label, Script::new(vec![]));
    std::fs::write(fixture.workspace.join("report.txt"), b"report content").expect("write");
    let service = fixture.harness.goal_service();
    let digest = service
        .workspace_state(&fixture.workspace)
        .expect("workspace state")
        .digest;
    let acceptance: AcceptanceSpec =
        serde_json::from_value(json!({"mode":"all","judge":"local","criteria":criteria}))
            .expect("acceptance");
    let mut record = goal_record(acceptance);
    let id = format!("goal:{label}");
    record.goal_id = id.clone();
    record.workspace_id = "workspace:evaluator-e2e".into();
    record.created_by = Some(pet_harness::goals::fold::GoalCreator::Model);
    if previous_evidence {
        let blob = fixture
            .harness
            .store()
            .put_blob(b"previous check evidence")
            .expect("evidence blob");
        record.evidence = vec![pet_harness::goals::Evidence {
            criterion_id: "gate".into(),
            goal_revision: 1,
            workspace_digest: digest,
            attempt: 1,
            evidence_ref: blob.digest,
            independence: pet_harness::goals::Independence::Machine,
            passed: true,
            proof_source: None,
        }];
    }
    service
        .save(record, None, &format!("create:{label}"))
        .expect("the goal is saved");
    let writer = fixture.workspace.join("report.txt");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({"path": writer, "content": "report content"}),
            delay_ms: None,
        }]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "goal.update".into(),
            arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("the check is ready"),
        ScriptedTurn::text(UNKNOWN),
    ]);
    let fixture = fixture.with_provider(Arc::new(ScriptedProvider::new(script)));
    fixture
        .harness
        .run_once(
            fixture.identity.clone().with_turn("turn:check-review"),
            &format!("submission:{label}"),
            &json!({"text": "finish the goal"}),
            ordinary_turn_control(),
        )
        .await
        .expect("the review turn runs");
    (fixture, id)
}

/// Check-only Local goals keep their original check-evidence contract: neither an optional
/// artifact nor prior evidence turns the review into a mandatory whole-goal coverage gate.
#[tokio::test(flavor = "multi_thread")]
async fn check_only_local_goal_does_not_gain_a_coverage_gate_from_optional_material() {
    let cases = [
        (
            "check-only-first",
            json!([exit_zero_check_criterion("gate")]),
            false,
        ),
        (
            "check-only-prior-evidence",
            json!([exit_zero_check_criterion("gate")]),
            true,
        ),
        (
            "check-only-optional-artifact",
            json!([
                exit_zero_check_criterion("gate"),
                artifact_criterion_required("appendix", "report.txt", false)
            ]),
            false,
        ),
    ];
    for (label, criteria, previous_evidence) in cases {
        let (fixture, id) = review_check_only_local_goal(label, criteria, previous_evidence).await;
        let service = fixture.harness.goal_service();
        let (_, goal) = service
            .read(&id)
            .expect("goal read")
            .expect("the goal is stored");
        assert_eq!(
            goal.status,
            GoalStatus::Completed,
            "{label}: the required check evidence completes the Local goal: {} ({:?})",
            goal.next_action,
            goal.last_review
        );
        let review = goal.last_review.as_ref().expect("the review ran");
        assert_eq!(review.verdict, EvaluatorVerdict::Unknown, "{label}");
        assert!(
            !review.coverage_judged,
            "{label}: check-only goals have no required model-reviewable coverage"
        );
        assert!(
            !goal.review_coverage_required(),
            "{label}: a check-only review is not a completion gate"
        );
    }
}

/// A manual-only Local goal has nothing for the independent evaluator to judge, so a review
/// request does not remove the user's attestation as the completion proof.
#[tokio::test(flavor = "multi_thread")]
async fn manual_only_local_goal_keeps_its_attestation_contract_after_a_review_request() {
    let (fixture, id) = review_local_goal_with_criteria(
        "local-manual-only",
        "Deliver section A",
        json!([manual_criterion("sign-off")]),
        PASS,
    )
    .await;
    let service = pet_harness::goals::GoalService::new(fixture.harness.store().clone());
    let (revision, before) = service
        .read(&id)
        .expect("goal read")
        .expect("the goal is stored");
    assert_ne!(before.status, GoalStatus::Completed);
    assert!(
        !before.review_coverage_required(),
        "a manual-only review is advice, not a completion gate"
    );
    let judged = before
        .evidence
        .iter()
        .find(|item| item.criterion_id == "sign-off")
        .expect("the turn recorded the manual criterion state");
    let attested = service
        .attest_manual(
            &id,
            revision,
            "sign-off",
            &judged.workspace_digest,
            judged.attempt,
            "mutation:local-manual-only",
        )
        .expect("the manual attestation lands");
    assert_eq!(
        attested.status,
        GoalStatus::Completed,
        "manual attestation remains the contract for a manual-only Local goal: {}",
        attested.next_action
    );
}

/// Optional artifacts never consume the budget required material needs, whatever their
/// declaration order; criterion ids and declared order stay stable.
#[tokio::test]
async fn required_artifacts_keep_their_budget_before_optional_artifacts_in_any_order() {
    let optional_size = REVIEW_FILE_MAX_BYTES as usize;
    let orders: [(&str, Vec<(&str, bool)>); 2] = [
        (
            "optional-first",
            vec![
                ("optional-a", false),
                ("optional-b", false),
                ("optional-c", false),
                ("file", true),
            ],
        ),
        (
            "required-first-reversed",
            vec![
                ("file", true),
                ("optional-c", false),
                ("optional-b", false),
                ("optional-a", false),
            ],
        ),
    ];
    for (label, order) in orders {
        let root = temp_root(&format!("priority-{label}"));
        let workspace = root.join("workspace");
        for id in ["optional-a", "optional-b", "optional-c"] {
            write_sized(&workspace.join(format!("{id}.bin")), optional_size);
        }
        std::fs::write(workspace.join("report.txt"), b"report content").expect("write");
        let store = open_store(&root);
        let criteria: Vec<Value> = order
            .iter()
            .map(|(id, required)| {
                let path = if *id == "file" {
                    "report.txt".to_string()
                } else {
                    format!("{id}.bin")
                };
                artifact_criterion_required(id, &path, *required)
            })
            .collect();
        let goal = goal_record(acceptance(Value::Array(criteria)));
        let request = request_for(&store, &goal, "turn:producer", &workspace);

        let ids: Vec<&str> = request
            .artifacts
            .iter()
            .map(|artifact| artifact.criterion_id.as_str())
            .collect();
        let expected: Vec<&str> = order.iter().map(|(id, _)| *id).collect();
        assert_eq!(
            ids, expected,
            "{label}: criterion ids keep their declared order"
        );
        let required = request
            .artifacts
            .iter()
            .find(|artifact| artifact.criterion_id == "file")
            .expect("the required artifact is present");
        assert_eq!(
            required.content, "report content",
            "{label}: the required artifact is not clipped by optional material"
        );
        assert!(
            !required.truncated,
            "{label}: required material is complete"
        );
        assert_eq!(
            request
                .artifacts
                .iter()
                .filter(|artifact| artifact.truncated)
                .count(),
            1,
            "{label}: only optional material is cut at the budget: {:?}",
            request
                .artifacts
                .iter()
                .map(|artifact| (artifact.criterion_id.as_str(), artifact.truncated))
                .collect::<Vec<_>>()
        );
        let outcome = evaluate(
            scripted(PASS).as_ref(),
            &store,
            &identity(),
            &request,
            &workspace,
            CancelToken::new(),
        )
        .await
        .expect("a verdict exists");
        assert_eq!(
            outcome.record.verdict,
            EvaluatorVerdict::Pass,
            "{label}: optional truncation cannot void the required material: {:?}",
            outcome.record.reason
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn an_unfinished_or_tool_proposing_judge_never_completes_the_goal() {
    let cases = [
        (
            "e2e-judge-tool-use",
            ScriptedTurn {
                tool_calls: vec![ScriptedToolCall {
                    name: "fs.write".into(),
                    arguments: json!({"path": "judge-tool.txt", "content": "must not run"}),
                    delay_ms: None,
                }],
                finish_reason: Some("tool_use".into()),
                ..ScriptedTurn::text(PASS)
            },
        ),
        ("e2e-judge-length", ScriptedTurn::length_with_text(PASS)),
    ];
    for (label, judge) in cases {
        let (fixture, id) = review_goal_with_judge(label, judge).await;
        let card = goal_status(&fixture, &id);
        assert_eq!(
            card["status"], "active",
            "{label}: an unfinished or tool-proposing judge answer cannot complete the goal: {card}"
        );
        assert!(
            !fixture.workspace.join("judge-tool.txt").exists(),
            "{label}: the judge's tool call was not executed"
        );
        let asked = fixture
            .provider
            .last_request()
            .expect("the judge was asked");
        assert!(asked.tools.is_empty(), "{label}: the judge holds no tool");
        let review_identity = fixture.identity.clone().with_turn("turn:review");
        let verdicts: Vec<_> = fixture
            .harness
            .store()
            .read_all_events(&review_identity.session_id, &review_identity.branch_id)
            .expect("events read")
            .into_iter()
            .filter(|event| {
                event.category == Category::Branch
                    && event.identity.turn_id.as_deref() == Some("turn:review")
                    && event.payload["kind"] == "evaluator_verdict"
            })
            .collect();
        assert_eq!(verdicts.len(), 1, "{label}: one verdict per review");
        assert_eq!(
            verdicts[0].payload["verdict"], "unknown",
            "{label}: no pass verdict may be persisted"
        );
    }
}

fn expected_verdict(answer: &str) -> &'static str {
    if answer == PASS {
        "pass"
    } else if answer == FAIL {
        "fail"
    } else {
        "unknown"
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn evaluator_judge_runs_in_a_distinct_reviewer_child_and_folds_its_verdict() {
    let mut reviewer = ReviewerEndpoint::answering("DONE");
    let (fixture, id) = evaluator_goal("child-evaluator", Some(reviewer.url()), true).await;
    let goal = fixture
        .harness
        .run_goal(&id, fixture.identity.clone(), CancelToken::new())
        .await
        .expect("the goal run returns its record");
    assert_eq!(
        goal.status,
        GoalStatus::Completed,
        "an evaluator DONE on a satisfied acceptance completes the goal: {goal:?}"
    );
    let card = goal_status(&fixture, &id);
    assert_eq!(card["acceptance"]["judge"], "evaluator");
    let parent_turn = goal
        .last_turn_id
        .clone()
        .expect("the goal turn that was reviewed");

    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(&parent_turn)
        .expect("bindings");
    assert_eq!(bindings.len(), 1);
    assert_eq!(bindings[0].state, "settled");
    assert_eq!(bindings[0].verdict.as_deref(), Some("done"));
    assert_eq!(bindings[0].goal_id, id);
    assert_eq!(
        bindings[0].criterion_revision,
        card["revision"].as_u64().unwrap()
    );
    // The parent's pool is reclaimed only once the evaluation settled: `end_turn` runs after
    // the fold, so a turn whose pool is already gone is a turn whose evaluator never spawned.
    assert!(
        fixture.harness.tasks().pool(&parent_turn).is_none(),
        "the parent turn is over, and it could only end after the reviewer settled"
    );
    let child = fixture
        .harness
        .store()
        .task_children(&parent_turn)
        .expect("children");
    assert_eq!(child.len(), 1);
    assert_eq!(child[0].workspace_mode, "read_only");
    assert_eq!(child[0].role_id.as_deref(), Some("reviewer"));
    assert_ne!(child[0].parent_session_id, child[0].child_session_id);
    assert_ne!(fixture.identity.session_id, child[0].child_session_id);
    let child_result = fixture
        .harness
        .store()
        .task_results(&parent_turn)
        .expect("results");
    assert_eq!(child_result.len(), 1);

    let request = reviewer.next_request(std::time::Duration::from_secs(30));
    let body_start = request
        .windows(4)
        .position(|window| window == b"\r\n\r\n")
        .unwrap()
        + 4;
    let body: Value = serde_json::from_slice(&request[body_start..]).expect("request JSON");
    // Everything the reviewer was sent — system section and task alike — is checked: the
    // material has to reach it, and the producer's own answer must not be anywhere in it.
    let prompt: String = body["messages"]
        .as_array()
        .expect("messages")
        .iter()
        .filter_map(|message| message["content"].as_str())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        prompt.contains("report content"),
        "the deliverable did not reach the reviewer: {prompt}"
    );
    assert!(
        !prompt.contains("PRODUCER-PRIVATE-ANSWER"),
        "the producer's answer reached the reviewer: {prompt}"
    );
    // `fs.read` is the only tool a reviewer child is offered; the wire spelling the OpenAI
    // protocol requires replaces the dot.
    let advertised: Vec<&str> = body["tools"]
        .as_array()
        .expect("the reviewer is offered a tool table")
        .iter()
        .filter_map(|tool| tool["function"]["name"].as_str())
        .collect();
    assert_eq!(advertised, ["fs_read"]);
    reviewer.close(std::time::Duration::from_secs(30));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_continue_verdict_never_completes_the_goal() {
    let mut reviewer = ReviewerEndpoint::answering("CONTINUE");
    let (fixture, id) = evaluator_goal("child-continue", Some(reviewer.url()), true).await;
    let goal = fixture
        .harness
        .run_goal(&id, fixture.identity.clone(), CancelToken::new())
        .await
        .expect("the goal run returns its record");
    assert_ne!(
        goal.status,
        GoalStatus::Completed,
        "a reviewer that says the work is incomplete cannot complete it: {goal:?}"
    );
    let parent_turn = goal.last_turn_id.clone().expect("the reviewed turn");
    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(&parent_turn)
        .expect("bindings");
    assert_eq!(bindings.len(), 1);
    assert_eq!(bindings[0].state, "settled");
    assert_eq!(
        bindings[0].verdict.as_deref(),
        Some("continue"),
        "the child's CONTINUE is what the binding records"
    );
    // The reviewer did run: the work was refused on its answer, not on a missing evaluator.
    let request = reviewer.next_request(std::time::Duration::from_secs(30));
    assert!(request.windows(4).any(|window| window == b"\r\n\r\n"));
    reviewer.close(std::time::Duration::from_secs(30));
}

#[tokio::test(flavor = "multi_thread")]
async fn unreadable_material_is_unknown_and_no_reviewer_is_asked() {
    // No reviewer is configured at all: if the missing rubric had not stopped the request,
    // the spawn would fail and the binding would say so instead of "unknown".
    let (fixture, id) = evaluator_goal("child-missing-material", None, false).await;
    let goal = fixture
        .harness
        .run_goal(&id, fixture.identity.clone(), CancelToken::new())
        .await
        .expect("the goal run returns its record");
    assert_ne!(
        goal.status,
        GoalStatus::Completed,
        "material that cannot be read proves nothing: {goal:?}"
    );
    let parent_turn = goal.last_turn_id.clone().expect("the reviewed turn");
    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(&parent_turn)
        .expect("bindings");
    assert_eq!(bindings.len(), 1);
    assert_eq!(bindings[0].state, "settled");
    assert_eq!(bindings[0].verdict.as_deref(), Some("unknown"));
    assert!(
        fixture
            .harness
            .store()
            .task_children(&parent_turn)
            .expect("children")
            .is_empty(),
        "nothing was shown to a reviewer, so no reviewer was started"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn cancelling_the_parent_cancels_the_reviewer_child() {
    let mut reviewer = ReviewerEndpoint::holding();
    let (fixture, id) = evaluator_goal("child-cancel", Some(reviewer.url()), true).await;
    let cancel = CancelToken::new();
    let harness = fixture.harness.clone();
    let identity = fixture.identity.clone();
    let goal_id = id.clone();
    let waiting = cancel.clone();
    let run = tokio::spawn(async move {
        harness
            .run_goal(&goal_id, identity, waiting)
            .await
            .expect("the goal run returns its record")
    });
    reviewer.next_request(std::time::Duration::from_secs(30));
    cancel.cancel(
        "user stopped the goal",
        &pet_kernel::time::now_rfc3339_millis(),
    );
    let goal = tokio::time::timeout(std::time::Duration::from_secs(30), run)
        .await
        .expect("the cancelled run returns instead of waiting out the reviewer")
        .expect("the goal run task did not panic");
    assert_ne!(
        goal.status,
        GoalStatus::Completed,
        "a cancelled review cannot complete the goal: {goal:?}"
    );
    let parent_turn = goal.last_turn_id.clone().expect("the reviewed turn");
    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(&parent_turn)
        .expect("bindings");
    assert_eq!(bindings.len(), 1);
    assert_eq!(
        bindings[0].state, "settled",
        "a cancelled review is settled at once, not left pending for a late answer"
    );
    assert_eq!(bindings[0].verdict.as_deref(), Some("unknown"));
    let child = fixture
        .harness
        .store()
        .task_children(&parent_turn)
        .expect("children");
    assert_eq!(child.len(), 1);
    assert_ne!(
        child[0].state, "running",
        "the parent's cancellation reached the reviewer child"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

// ---------------------------------------------------------------------------
// 7. The evaluator a goal names is required, not optional
// ---------------------------------------------------------------------------

/// A host-created goal judged by the evaluator, with the caller's own criteria.
///
/// Every test below starts from the same fact: the person chose `judge: evaluator` when the
/// goal was created. What the producer does afterwards must not be able to undo that choice.
fn evaluator_goal_with_criteria(
    label: &str,
    criteria: Value,
    reviewer_endpoint: Option<&str>,
) -> (Fixture, String) {
    const GOAL_ID: &str = "goal:evaluator-gate";
    let fixture = Fixture::new(label, Script::new(vec![]));
    if let Some(endpoint) = reviewer_endpoint {
        configure_reviewer(&fixture, endpoint);
    }
    let port = pet_harness::goals::HarnessGoalPort::new(
        fixture.harness.store().clone(),
        "workspace:evaluator-e2e",
        "config:workspace:evaluator-e2e",
    );
    let created = pet_rpc::GoalPort::create(
        &port,
        &json!({
            "objective": "Deliver an approved report",
            "acceptance": {"mode": "all", "judge": "evaluator", "criteria": criteria},
            "confirmedBy": "user_clicked_continue_until_done",
            "mutationId": format!("create:{label}"),
            "goalId": GOAL_ID,
            // One work turn: a goal that kept buying turns on a non-passing verdict would run
            // past the script, and the question here is what the first turn decides.
            "budget": {"maxContinuations": 1},
            "identity": fixture.identity.to_value(),
        }),
    )
    .expect("the host creates the evaluator goal");
    assert_eq!(created["accepted"], true, "{created}");
    (fixture, GOAL_ID.to_string())
}

/// The same goal without a continuation budget: the bound this test looks for must come from
/// the stagnation rule, not from a number the test supplied.
fn evaluator_goal_without_budget(
    label: &str,
    criteria: Value,
    reviewer_endpoint: Option<&str>,
) -> (Fixture, String) {
    const GOAL_ID: &str = "goal:evaluator-unbounded";
    let fixture = Fixture::new(label, Script::new(vec![]));
    if let Some(endpoint) = reviewer_endpoint {
        configure_reviewer(&fixture, endpoint);
    }
    let port = pet_harness::goals::HarnessGoalPort::new(
        fixture.harness.store().clone(),
        "workspace:evaluator-e2e",
        "config:workspace:evaluator-e2e",
    );
    let created = pet_rpc::GoalPort::create(
        &port,
        &json!({
            "objective": "Deliver an approved report",
            "acceptance": {"mode": "all", "judge": "evaluator", "criteria": criteria},
            "confirmedBy": "user_clicked_continue_until_done",
            "mutationId": format!("create:{label}"),
            "goalId": GOAL_ID,
            "identity": fixture.identity.to_value(),
        }),
    )
    .expect("the host creates the evaluator goal");
    assert_eq!(created["accepted"], true, "{created}");
    (fixture, GOAL_ID.to_string())
}

/// A check that holds until the test releases it, and tells the test when it started.
///
/// The flag files live under `target/`, which the workspace walk excludes: only the check's
/// own behaviour can move them, so the test controls exactly when the check begins and ends.
fn barrier_check_criterion() -> Value {
    let command = if cfg!(windows) {
        json!([
            "C:/Windows/System32/cmd.exe",
            "/D",
            "/C",
            r"echo x>target\started.flag & for /l %i in (1,1,300) do if not exist target\release.flag ping -n 2 127.0.0.1 >NUL"
        ])
    } else {
        json!([
            "/bin/sh",
            "-c",
            "echo x > target/started.flag; while [ ! -f target/release.flag ]; do sleep 0.1; done"
        ])
    };
    json!({
        "id": "gate",
        "statement": "the slow condition holds",
        "required": true,
        "kind": "check",
        "independence": "machine",
        "evidence": {
            "command": command,
            "cwd": ".",
            "timeoutMs": 60000,
            "maxOutputBytes": 4096,
            "expectedExit": 0
        }
    })
}

fn manual_criterion(id: &str) -> Value {
    json!({
        "id": id,
        "statement": "the user accepts the report",
        "required": true,
        "kind": "manual",
        "evidence": {},
        "independence": "user_attested"
    })
}

fn wait_for_file(path: &Path, limit: std::time::Duration) {
    let started = std::time::Instant::now();
    while !path.exists() {
        assert!(
            started.elapsed() < limit,
            "the barrier file {path:?} never appeared"
        );
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
}

fn with_turn_script(fixture: Fixture, script: Script) -> Fixture {
    fixture.with_provider(Arc::new(ScriptedProvider::new(script)))
}

fn write_report_turn(fixture: &Fixture) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.write".into(),
        arguments: json!({"path": fixture.workspace.join("report.txt"), "content": "report content"}),
        delay_ms: None,
    }])
}

/// Writes `report.txt` with different bytes every round: the tree moves, while the question the
/// acceptance asks stays the one that is unanswered.
fn rewriting_report_turn(fixture: &Fixture, round: usize) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.write".into(),
        arguments: json!({
            "path": fixture.workspace.join("report.txt"),
            "content": format!("report content round {round}")
        }),
        delay_ms: None,
    }])
}

/// A goal a model created earlier, judged by the evaluator with one required artifact.
///
/// `goal.update` is offered for a model-created goal in this workspace, and the ordinary turn
/// below is the one that submits it. The artifact is the file that turn writes, so the
/// material the reviewer reads and the acceptance it is judged against are the same bytes.
fn ordinary_turn_evaluator_goal(label: &str, reviewer_endpoint: Option<&str>) -> (Fixture, String) {
    let fixture = Fixture::new(label, Script::new(vec![]));
    if let Some(endpoint) = reviewer_endpoint {
        configure_reviewer(&fixture, endpoint);
    }
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({
        "mode": "all",
        "judge": "evaluator",
        "criteria": [artifact_criterion("file", "report.txt")],
    }))
    .expect("acceptance");
    let mut record = goal_record(acceptance);
    record.goal_id = "goal:ordinary-reviewed".into();
    record.workspace_id = "workspace:evaluator-e2e".into();
    record.created_by = Some(pet_harness::goals::fold::GoalCreator::Model);
    fixture
        .harness
        .goal_service()
        .save(record, None, "create:ordinary-reviewed")
        .expect("the goal is saved");
    (fixture, "goal:ordinary-reviewed".to_string())
}

fn ordinary_turn_control() -> TurnControl {
    TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    }
}

/// A required artifact the producer never asks to review still needs the evaluator: the
/// acceptance the person created names it, and a turn that never submitted for review must not
/// complete on the engine's own artifact check alone.
///
/// Red before the fix: the goal completed with zero evaluator bindings (the producer's silence
/// was read as "no review needed"), and a `CONTINUE` reviewer still completed it because no
/// reviewer was ever started.
#[tokio::test(flavor = "multi_thread")]
async fn an_evaluator_goal_reviews_a_turn_the_producer_never_submitted() {
    for (label, answer, completes) in [
        ("auto-review-done", "DONE", true),
        ("auto-review-continue", "CONTINUE", false),
    ] {
        let mut reviewer = ReviewerEndpoint::answering(answer);
        let (fixture, id) = evaluator_goal_with_criteria(
            label,
            json!([artifact_criterion("file", "report.txt")]),
            Some(reviewer.url()),
        );
        let write = write_report_turn(&fixture);
        let fixture = with_turn_script(
            fixture,
            Script::new(vec![
                write,
                // No `goal.update`: nothing asked for a review.
                ScriptedTurn::text("The report is ready."),
            ]),
        );
        let goal = fixture
            .harness
            .run_goal(&id, fixture.identity.clone(), CancelToken::new())
            .await
            .expect("the goal run returns its record");
        let parent_turn = goal.last_turn_id.clone().expect("the reviewed turn");
        let bindings = fixture
            .harness
            .store()
            .task_evaluator_bindings(&parent_turn)
            .expect("bindings");
        assert_eq!(
            bindings.len(),
            1,
            "{label}: a goal the host handed to the evaluator is reviewed even when the \
             producer never asked, {goal:?}"
        );
        assert_eq!(bindings[0].state, "settled", "{label}");
        assert_eq!(
            goal.status == GoalStatus::Completed,
            completes,
            "{label}: completion follows the evaluator's own verdict, {goal:?}"
        );
        // The reviewer really was asked: this is a review that happened, not a verdict the
        // harness invented.
        let request = reviewer.next_request(std::time::Duration::from_secs(30));
        assert!(
            request.windows(4).any(|window| window == b"\r\n\r\n"),
            "{label}: the reviewer was asked"
        );
        reviewer.close(std::time::Duration::from_secs(30));
    }
}

/// A pinned in-harness judge cannot stand in for the evaluator the acceptance names.
///
/// The judge here would pass; the point is that it is never asked. Red before the fix: the
/// rubric evidence said `judged` (the pinned process judge ran) and the goal completed.
struct PassingJudge;

impl pet_harness::goals::service::RubricJudge for PassingJudge {
    fn judge<'a>(
        &'a self,
        _criterion: &'a pet_harness::goals::Criterion,
        _rubric: &'a [u8],
        mut context: pet_kernel::VerifyContext,
    ) -> pet_kernel::BoxFut<'a, Result<pet_kernel::ports::VerificationOutcome, String>> {
        use pet_kernel::Verifier;
        Box::pin(async move {
            context.spec.command = if cfg!(windows) {
                vec![
                    "C:/Windows/System32/cmd.exe".into(),
                    "/D".into(),
                    "/C".into(),
                    "exit 0".into(),
                ]
            } else {
                vec!["/bin/sh".into(), "-c".into(), "exit 0".into()]
            };
            pet_loop::ProcessVerifier::new().verify(context).await
        })
    }
}

#[tokio::test]
async fn an_evaluator_goal_never_falls_back_to_the_pinned_judge() {
    let root = temp_root("no-pinned-fallback");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    let rubric = store
        .put_blob(b"rubric text")
        .expect("the rubric is durable");
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({
        "mode": "all",
        "judge": "evaluator",
        "criteria": [rubric_criterion("quality", &format!("blob:{}", rubric.digest), &rubric.digest)]
    }))
    .expect("acceptance");
    let mut record = goal_record(acceptance);
    record.goal_id = "goal:no-pinned-fallback".into();
    let service = pet_harness::goals::GoalService::new(store.clone())
        .with_rubric_judge("judge:test".into(), Arc::new(PassingJudge));
    service
        .save(record, None, "create:no-pinned-fallback")
        .expect("the goal is saved");

    let turn = TurnObservation {
        turn_id: "turn:producer".into(),
        attempt: 1,
        workspace_digest: String::new(),
        content_digest: String::new(),
        action_digest: sha256_digest(b"answer"),
        artifact_digest: sha256_digest(b"answer"),
        new_facts_digest: sha256_digest(b"facts"),
        work_requests: 0,
        active_ms: 0,
        waiting_user: false,
        blocked: false,
        model_done: true,
        evidence: vec![],
    };
    let result = service
        .evaluate_turn("goal:no-pinned-fallback", turn, &workspace, &identity())
        .await
        .expect("the turn is judged");
    assert_ne!(
        result.status,
        GoalStatus::Completed,
        "an acceptance handed to the evaluator does not complete on the in-harness judge: {result:?}"
    );
    let detail: Value = serde_json::from_slice(
        &store
            .get_blob(&result.evidence[0].evidence_ref)
            .expect("the evidence is durable"),
    )
    .expect("the evidence is JSON");
    assert_eq!(
        detail["status"], "evaluator_required",
        "the rubric criterion says why it has no verdict: {detail}"
    );
    assert_eq!(detail["passed"], false, "{detail}");
}

/// A stop that lands while the acceptance is still being checked wins over the completion the
/// review made possible, and the pass it produced is not reusable.
///
/// The check is held on a real barrier — the test waits for the check to *start*, stops the
/// goal, and only then releases it — and the acceptance keeps a required manual criterion so a
/// `waiting_review` would be reachable if the stop were mishandled. Red before the fix: the
/// reviewer said DONE, the check passed after the stop, and `Completed` (or a park waiting for
/// a person) was saved.
#[tokio::test(flavor = "multi_thread")]
async fn a_cancelled_parent_cannot_complete_a_review_it_stopped() {
    let mut reviewer = ReviewerEndpoint::answering("DONE");
    let (fixture, id) = evaluator_goal_with_criteria(
        "cancel-during-check",
        json!([
            artifact_criterion("file", "report.txt"),
            barrier_check_criterion(),
            manual_criterion("sign-off"),
        ]),
        Some(reviewer.url()),
    );
    std::fs::create_dir_all(fixture.workspace.join("target")).expect("barrier directory");
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The report is ready."),
        ]),
    );
    let cancel = CancelToken::new();
    let harness = fixture.harness.clone();
    let identity = fixture.identity.clone();
    let goal_id = id.clone();
    let waiting = cancel.clone();
    let run = tokio::spawn(async move {
        harness
            .run_goal(&goal_id, identity, waiting)
            .await
            .expect("the goal run returns its record")
    });
    // The reviewer's answer is written as soon as its request is read, and the required check
    // runs only after a verdict: the barrier file below is what proves the answer landed.
    reviewer.next_request(std::time::Duration::from_secs(60));
    // The verdict is in; the barrier proves the check really started before the stop landed.
    let started = fixture.workspace.join("target").join("started.flag");
    wait_for_file(&started, std::time::Duration::from_secs(60));
    cancel.cancel(
        "user stopped the goal",
        &pet_kernel::time::now_rfc3339_millis(),
    );
    std::fs::write(
        fixture.workspace.join("target").join("release.flag"),
        b"released",
    )
    .expect("the barrier is released");
    let goal = tokio::time::timeout(std::time::Duration::from_secs(60), run)
        .await
        .expect("the cancelled run returns instead of finishing the check")
        .expect("the goal run task did not panic");
    assert_eq!(
        goal.status,
        GoalStatus::Cancelled,
        "a stop that beat the goal save leaves the goal cancelled, never completed or parked: {goal:?}"
    );
    let card = goal_status(&fixture, &id);
    assert!(
        card.get("lastReview").is_none() || card["lastReview"].is_null(),
        "the stopped turn's pass is not a reusable fact: {card}"
    );
    assert!(
        card["evidence"]
            .as_array()
            .is_some_and(|rows| rows.iter().all(|row| row["passed"] != true)),
        "a stopped turn's evidence is not a judged result: {card}"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

/// An ordinary (non-goal) turn that submits a goal for review gets a real verdict.
///
/// The terminal sink used to sweep the turn's children before `finish_parent` could start the
/// reviewer, so every ordinary-turn submission settled `unknown` — the review was a documented
/// entry point that silently never ran. The sweep now waits for the review, and the review runs
/// with the turn's own child pool and its own stop token.
///
/// This test is the reason the deferral exists: `DONE` completes the goal with exactly one
/// settled binding whose verdict, digest and evidence are the reviewed ones; `CONTINUE` leaves
/// the goal open with its verdict on record.
#[tokio::test(flavor = "multi_thread")]
async fn an_ordinary_turn_s_review_runs_to_a_verdict() {
    for (label, answer, verdict, completes) in [
        ("ordinary-review-done", "DONE", "done", true),
        ("ordinary-review-continue", "CONTINUE", "continue", false),
    ] {
        let mut reviewer = ReviewerEndpoint::answering(answer);
        let (fixture, id) = ordinary_turn_evaluator_goal(label, Some(reviewer.url()));
        let write = write_report_turn(&fixture);
        let fixture = with_turn_script(
            fixture,
            Script::new(vec![
                write,
                ScriptedTurn::tool_use(vec![ScriptedToolCall {
                    name: "goal.update".into(),
                    arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                    delay_ms: None,
                }]),
                ScriptedTurn::text("The report is ready."),
            ]),
        );
        let report = tokio::time::timeout(
            std::time::Duration::from_secs(60),
            fixture.harness.run_once(
                fixture.identity.clone().with_turn("turn:ordinary-review"),
                "submission:ordinary-review",
                &json!({"text": "finish the goal"}),
                ordinary_turn_control(),
            ),
        )
        .await
        .expect("the ordinary turn returns")
        .expect("the turn runs");
        assert_eq!(report.turn_id, "turn:ordinary-review");

        // The reviewer really was asked and answered: this is a verdict, not a silent refusal.
        let request = reviewer.next_request(std::time::Duration::from_secs(60));
        assert!(request.windows(4).any(|window| window == b"\r\n\r\n"));

        let card = goal_status(&fixture, &id);
        assert_eq!(card["status"] == "completed", completes, "{label}: {card}");
        let bindings = fixture
            .harness
            .store()
            .task_evaluator_bindings("turn:ordinary-review")
            .expect("bindings");
        assert_eq!(bindings.len(), 1, "{label}: one review, one binding");
        assert_eq!(bindings[0].state, "settled", "{label}");
        assert_eq!(bindings[0].verdict.as_deref(), Some(verdict), "{label}");
        assert_eq!(bindings[0].goal_id, id, "{label}");
        // The verdict is bound to the tree the turn's evidence was recorded under, and the
        // request's artifact reference is the file that turn wrote.
        let evidence_digest = card["evidence"]
            .as_array()
            .and_then(|rows| rows.first())
            .and_then(|row| row["workspaceDigest"].as_str())
            .expect("the evidence digest");
        assert_eq!(
            bindings[0].workspace_digest, evidence_digest,
            "{label}: the verdict is bound to the judged tree"
        );
        let written = pet_kernel::canonical::sha256_digest(b"report content");
        assert!(
            bindings[0].artifact_refs.contains(&written),
            "{label}: the reviewed material is the write this turn made: {:?}",
            bindings[0].artifact_refs
        );
        // Completion carries the evaluator's verdict, and the artifact the reviewer read.
        assert_eq!(
            card["lastReview"]["verdict"].as_str(),
            Some(if completes { "pass" } else { "fail" }),
            "{label}: {card}"
        );
        let artifact = card["evidence"]
            .as_array()
            .and_then(|rows| rows.iter().find(|row| row["criterionId"] == "file"))
            .expect("the artifact evidence");
        assert_eq!(artifact["passed"], true, "{label}: {artifact}");

        assert!(
            fixture
                .harness
                .store()
                .task_children("turn:ordinary-review")
                .expect("children")
                .iter()
                .all(|child| child.state != "running"),
            "{label}: no reviewer outlives the turn"
        );
        assert!(
            !bindings.iter().any(|binding| binding.state == "pending"),
            "{label}: no binding is left for a late answer"
        );
        reviewer.close(std::time::Duration::from_secs(30));
    }
}

/// Plants the three ways a `goal.update` review request can be unreadable, as a turn's own
/// durable records: bytes that are not JSON, a reference nothing was stored under, and a
/// `succeeded` result with no output reference at all.
///
/// The first call's own arguments record is unreadable too, so its diagnostic can name no
/// goal — the turn is all that is left to attach it to.
fn plant_unreadable_review_requests(store: &Store, identity: &Identity) {
    let broken = store
        .put_blob(b"review requested, but nobody wrote JSON")
        .expect("the unparsable output is durable");
    let arguments = store
        .put_blob(br#"{"goalId":"goal:broken","status":"submit_review"}"#)
        .expect("the call's arguments are durable");
    let blob_ref = |blob: &pet_kernel::BlobRef| serde_json::to_value(blob).expect("blob ref");
    // A reference nothing was stored under, in the shape the store validated every other
    // reference into.
    let mut nothing = serde_json::to_value(&arguments).expect("blob ref");
    nothing["digest"] = json!(format!("sha256:{}", "0".repeat(64)));

    let cases = [
        (
            "operation:not-json",
            nothing.clone(),
            Some(blob_ref(&broken)),
        ),
        (
            "operation:missing-blob",
            blob_ref(&arguments),
            Some(nothing.clone()),
        ),
        ("operation:no-output", blob_ref(&arguments), None),
    ];
    let mut events = Vec::new();
    for (index, (operation, arguments_ref, output)) in cases.into_iter().enumerate() {
        let mut call = json!({
            "operationId": operation,
            "toolName": "goal.update",
            "toolImplementationVersion": "goal-update-v1",
            "argumentsDigest": sha256_digest(b"{}"),
            "effectClass": "read",
            "target": {"targetKind": "file", "normalizedTarget": "goals/review.json"},
        });
        call["argumentsRef"] = arguments_ref;
        events.push(NewEvent::new(
            format!("event:discovery-call{index}"),
            Category::ToolCall,
            identity,
            call,
        ));
        let mut result = json!({
            "operationId": operation,
            "outcome": "succeeded",
            "pairState": "paired",
        });
        if let Some(output) = output {
            result["outputRef"] = output;
        }
        events.push(NewEvent::new(
            format!("event:discovery-result{index}"),
            Category::ToolResult,
            identity,
            result,
        ));
    }
    let written = store.append_events(events).expect("the turn's records");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .expect("sequences");
    store
        .publish_through(&identity.session_id, &identity.branch_id, last)
        .expect("the turn's records are published");
}

/// The durable diagnostics a turn's unreadable review requests left, as `(defect, goalId)`.
fn discovery_rows(store: &Store, turn: &str) -> Vec<(String, Option<String>)> {
    store
        .audit_log(500)
        .expect("the audit log reads")
        .into_iter()
        .filter(|row| row.kind == "turn_review_unreadable" && row.detail["turnId"] == turn)
        .map(|row| {
            (
                row.detail["defect"]
                    .as_str()
                    .unwrap_or_default()
                    .to_string(),
                row.detail["goalId"].as_str().map(str::to_owned),
            )
        })
        .collect()
}

/// A review request nobody could read is a durable diagnostic, and the turn's readable
/// requests still reach their reviews.
///
/// Red before the fix: the three defects were a line on stderr (or, for a result with no
/// `outputRef`, nothing at all), so the goal stayed `active` with `nextAction: "continue"`, the
/// card said nothing, and a restart lost the fact entirely. The healthy goal's review must be
/// unaffected — one broken record cannot drop the turn's other requests.
#[tokio::test(flavor = "multi_thread")]
async fn an_unreadable_review_request_is_durable_and_the_healthy_review_still_runs() {
    let mut reviewer = ReviewerEndpoint::answering("DONE");
    let (fixture, healthy) =
        ordinary_turn_evaluator_goal("discovery-durable", Some(reviewer.url()));
    let store = fixture.harness.store().clone();
    // The goal two of the planted calls name: a review that never ran must not complete it.
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({
        "mode": "all",
        "judge": "evaluator",
        "criteria": [artifact_criterion("file", "report.txt")],
    }))
    .expect("acceptance");
    let mut broken = goal_record(acceptance);
    broken.goal_id = "goal:broken".into();
    broken.workspace_id = "workspace:evaluator-e2e".into();
    broken.created_by = Some(pet_harness::goals::fold::GoalCreator::Model);
    fixture
        .harness
        .goal_service()
        .save(broken, None, "create:broken")
        .expect("the goal the broken calls name is saved");

    let turn = "turn:discovery";
    plant_unreadable_review_requests(&store, &fixture.identity.clone().with_turn(turn));

    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": healthy, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The report is ready."),
        ]),
    );
    let report = tokio::time::timeout(
        std::time::Duration::from_secs(60),
        fixture.harness.run_once(
            fixture.identity.clone().with_turn(turn),
            "submission:discovery",
            &json!({"text": "finish the goal"}),
            ordinary_turn_control(),
        ),
    )
    .await
    .expect("the ordinary turn returns")
    .expect("the turn runs");
    assert_eq!(report.turn_id, turn);
    // The healthy review really asked and answered.
    reviewer.next_request(std::time::Duration::from_secs(60));

    let healthy_card = goal_status(&fixture, &healthy);
    assert_eq!(
        healthy_card["status"], "completed",
        "the readable request is still reviewed: {healthy_card}"
    );
    assert_eq!(
        healthy_card["lastReview"]["verdict"].as_str(),
        Some("pass"),
        "{healthy_card}"
    );
    let broken_card = goal_status(&fixture, "goal:broken");
    assert_eq!(
        broken_card["status"], "active",
        "a review that never ran cannot complete the goal it named: {broken_card}"
    );
    assert_eq!(
        broken_card["nextAction"]
            .as_str()
            .map(|text| text.contains("could not be read")),
        Some(true),
        "the card carries the discovery failure: {broken_card}"
    );
    let bindings = store.task_evaluator_bindings(turn).expect("bindings");
    assert_eq!(
        bindings.len(),
        1,
        "one review, for the one readable request: {bindings:?}"
    );
    assert_eq!(bindings[0].goal_id, healthy, "{bindings:?}");

    // One durable row per defect, each naming its turn; only the two whose call records are
    // readable can name their goal.
    let rows = discovery_rows(&store, turn);
    let defects: std::collections::BTreeSet<&str> =
        rows.iter().map(|(defect, _)| defect.as_str()).collect();
    assert_eq!(
        defects,
        ["outputMissing", "outputNotJson", "outputUnreadable"]
            .into_iter()
            .collect::<std::collections::BTreeSet<_>>(),
        "{rows:?}"
    );
    assert_eq!(
        rows.iter()
            .filter(|(_, goal)| goal.as_deref() == Some("goal:broken"))
            .count(),
        2,
        "both readable call records name the goal they submitted: {rows:?}"
    );
    assert!(
        rows.iter().any(|(_, goal)| goal.is_none()),
        "an unreadable call record still leaves a turn-level diagnostic: {rows:?}"
    );

    // The diagnostics are in the store, not in this process: a restart reads them back. Every
    // handle to the store must be gone first — a held clone is a held lease — so the restart
    // waits for it, exactly as a second process would.
    let root = fixture.root.clone();
    let workspace = fixture.workspace.clone();
    drop(store);
    drop(fixture);
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
    let reopened = loop {
        match Harness::open(recovery_config(&root, &workspace)) {
            Ok(harness) => break harness,
            Err(_) if std::time::Instant::now() < deadline => {
                std::thread::sleep(std::time::Duration::from_millis(50));
            }
            Err(error) => panic!("the store never reopened: {error}"),
        }
    };
    assert_eq!(
        discovery_rows(reopened.store(), turn),
        rows,
        "the diagnostics survive a restart"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

/// The ordinary turn's stop reaches the review it started, and the deferred sweep still runs.
///
/// A stop that lands while the reviewer is still waiting has to leave no reusable pass and no
/// live child; the goal cannot complete on a verdict it never received.
#[tokio::test(flavor = "multi_thread")]
async fn a_cancelled_ordinary_turn_review_keeps_no_pass() {
    let mut reviewer = ReviewerEndpoint::holding();
    let (fixture, id) =
        ordinary_turn_evaluator_goal("ordinary-review-cancelled", Some(reviewer.url()));
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The report is ready."),
        ]),
    );
    let cancel = CancelToken::new();
    let control = TurnControl {
        cancel: cancel.clone(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let harness = fixture.harness.clone();
    let turn_identity = fixture.identity.clone().with_turn("turn:ordinary-review");
    let turn = tokio::spawn(async move {
        harness
            .run_once(
                turn_identity,
                "submission:ordinary-review",
                &json!({"text": "finish the goal"}),
                control,
            )
            .await
    });
    reviewer.next_request(std::time::Duration::from_secs(60));
    cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
    tokio::time::timeout(std::time::Duration::from_secs(60), turn)
        .await
        .expect("the ordinary turn returns instead of waiting out the reviewer")
        .expect("the turn task did not panic")
        .expect("the turn returns its report");

    let card = goal_status(&fixture, &id);
    assert_ne!(
        card["status"], "completed",
        "a stopped review cannot complete the goal: {card}"
    );
    assert!(
        card.get("lastReview").is_none() || card["lastReview"].is_null(),
        "the stopped review left no reusable pass: {card}"
    );
    let children = fixture
        .harness
        .store()
        .task_children("turn:ordinary-review")
        .expect("children");
    assert!(
        children.iter().all(|child| child.state != "running"),
        "the deferred sweep still ran after the stopped review: {children:?}"
    );
    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings("turn:ordinary-review")
        .expect("bindings");
    assert_eq!(bindings.len(), 1);
    assert_eq!(bindings[0].state, "settled");
    assert_eq!(
        bindings[0].verdict.as_deref(),
        Some("unknown"),
        "a stopped review is unknown, never a late pass"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

// ---------------------------------------------------------------------------
// 7b. A stop that names the turn, and a stop that names a turn already gone
// ---------------------------------------------------------------------------

/// A stop sent through the product's own `cancel` port reaches the review the named turn
/// started, even though that turn's terminal may already be sealed.
///
/// The turn is named explicitly (`expected_turn`): the check and the stop are one decision, so a
/// review token registered for that turn is what the stop has to find. The answer must name the
/// turn that was stopped, and the review must settle as `unknown` — no pass, no completed goal,
/// no reviewer left running.
#[tokio::test(flavor = "multi_thread")]
async fn a_named_stop_through_the_cancel_port_ends_the_ordinary_review() {
    const TURN: &str = "turn:ordinary-rpc-stop";
    let mut reviewer = ReviewerEndpoint::holding();
    let (fixture, id) = ordinary_turn_evaluator_goal("ordinary-rpc-stop", Some(reviewer.url()));
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The report is ready."),
        ]),
    );
    let harness = fixture.harness.clone();
    let identity = fixture.identity.clone().with_turn(TURN);
    let control = fixture.control();
    let turn = tokio::spawn(async move {
        harness
            .run_once(
                identity,
                "submission:ordinary-rpc-stop",
                &json!({"text": "finish the goal"}),
                control,
            )
            .await
    });
    reviewer.next_request(std::time::Duration::from_secs(60));

    let stop = pet_rpc::Backend::cancel(
        fixture.harness.as_ref(),
        &fixture.identity,
        Some(TURN),
        "user_stop",
    )
    .expect("the stop names the turn whose review is in flight");
    assert_eq!(
        stop.turn_id, TURN,
        "the ack names the turn the caller stopped, not a lookup"
    );
    assert!(
        stop.ack_sequence >= 1,
        "the ack carries a sequence: {stop:?}"
    );

    let report = tokio::time::timeout(std::time::Duration::from_secs(60), turn)
        .await
        .expect("the ordinary turn returns instead of waiting out the reviewer")
        .expect("the turn task did not panic")
        .expect("the turn returns its report");
    assert_eq!(report.turn_id, TURN);

    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(TURN)
        .expect("bindings");
    assert_eq!(bindings.len(), 1, "one review, one binding");
    assert_eq!(bindings[0].state, "settled");
    assert_eq!(
        bindings[0].verdict.as_deref(),
        Some("unknown"),
        "a review the port stopped is unknown, never a late pass"
    );

    let card = goal_status(&fixture, &id);
    assert_ne!(
        card["status"], "completed",
        "a stopped review cannot complete the goal: {card}"
    );
    assert_ne!(
        card["lastReview"]["verdict"].as_str(),
        Some("pass"),
        "no PASS was recorded for a stopped review: {card}"
    );

    // The stop's own close ran: the reviewer child is not still running afterwards.
    let children = fixture
        .harness
        .store()
        .task_children(TURN)
        .expect("children");
    assert_eq!(children.len(), 1, "the review had exactly one child");
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    loop {
        let state = fixture
            .harness
            .store()
            .task_children(TURN)
            .expect("children")
            .into_iter()
            .next()
            .expect("the reviewer child's row")
            .state;
        if state != "running" {
            break;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "the reviewer outlived the stop: {state}"
        );
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    reviewer.close(std::time::Duration::from_secs(30));
}

/// A stop that names an already-ended turn is refused, and the successor keeps running.
///
/// The named turn is the contract: a stop sent late has to report that it has nothing to stop,
/// never fall back to "whatever is running here" and cancel the next turn's work.
#[tokio::test(flavor = "multi_thread")]
async fn a_late_stop_naming_an_ended_turn_does_not_stop_its_successor() {
    const FIRST: &str = "turn:stop-first";
    const SECOND: &str = "turn:stop-second";
    let (fixture, _id) = ordinary_turn_evaluator_goal("late-stop", None);
    // The successor stays inside one model request long enough for the late stop to land
    // while it is genuinely running.
    let mut slow = ScriptedTurn::text("the second answer");
    slow.delay_ms = Some(3_000);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![ScriptedTurn::text("the first answer"), slow]),
    );
    let first = fixture
        .harness
        .run_once(
            fixture.identity.clone().with_turn(FIRST),
            "submission:stop-first",
            &json!({"text": "first"}),
            fixture.control(),
        )
        .await
        .expect("the first turn runs");
    assert_eq!(first.turn_id, FIRST);

    let harness = fixture.harness.clone();
    let identity = fixture.identity.clone().with_turn(SECOND);
    let second = tokio::spawn(async move {
        harness
            .run_once(
                identity,
                "submission:stop-second",
                &json!({"text": "second"}),
                ordinary_turn_control(),
            )
            .await
    });
    let session = fixture.identity.session_id.clone();
    let branch = fixture.identity.branch_id.clone();
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    loop {
        let running = pet_rpc::Backend::running_turn(fixture.harness.as_ref(), &session, &branch);
        if running.as_deref() == Some(SECOND) {
            break;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "the successor never started: {running:?}"
        );
        tokio::time::sleep(std::time::Duration::from_millis(5)).await;
    }

    let late = pet_rpc::Backend::cancel(
        fixture.harness.as_ref(),
        &fixture.identity,
        Some(FIRST),
        "user_stop",
    )
    .expect_err("a stop naming an ended turn is refused, never applied to its successor");
    assert_eq!(
        late.code,
        pet_rpc::RpcCode::NotAttached,
        "the refusal names the state, not a harness fault: {late:?}"
    );
    let data = late
        .data
        .as_ref()
        .expect("the refusal names the turn that really holds the branch");
    assert_eq!(data["requestedTurnId"].as_str(), Some(FIRST));
    assert_eq!(data["runningTurnId"].as_str(), Some(SECOND));

    let report = tokio::time::timeout(std::time::Duration::from_secs(60), second)
        .await
        .expect("the successor returns on its own")
        .expect("the successor task did not panic")
        .expect("the successor returns its report");
    assert_eq!(report.turn_id, SECOND);
    assert_ne!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Cancelled,
        "the late stop cancelled the successor: {report:?}"
    );
    assert_eq!(
        report.answer, "the second answer",
        "the successor delivered its own answer"
    );
    assert_eq!(
        pet_rpc::Backend::running_turn(fixture.harness.as_ref(), &session, &branch),
        None,
        "the successor's claim is released when it ends"
    );
}

/// The turn's one finishing sweep reaps a plain sibling and keeps a detached one.
///
/// A turn that **ended** runs its `OrdinaryTurnLifetime` sweep once: everything it started and
/// did not authorize to
/// outlive it is cancelled and recorded, and a detached child is left alone. The assertions are
/// the sweep — with it deleted the plain sibling would still be `running` past this deadline.
///
/// The siblings wait on a reviewer endpoint that holds **every** connection. A single-connection
/// endpoint would drop its listener the moment the cancelled plain sibling's socket closed,
/// reset the still-waiting detached child, and settle it as a provider failure — a fixture
/// artefact that looks like the turn's doing. Both children also state a long explicit
/// `deadlineMs`, so nothing but the sweep can end them inside this test's window.
#[tokio::test(flavor = "multi_thread")]
async fn the_final_sweep_reaps_a_plain_sibling_and_keeps_the_detached_one() {
    const TURN: &str = "turn:sibling-sweep";
    let mut reviewer = ReviewerEndpoint::holding();
    let (fixture, _id) = ordinary_turn_evaluator_goal("sibling-sweep", Some(reviewer.url()));
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "task.spawn".into(),
                    arguments: json!({
                        "task": "a plain sibling the turn's end has to collect",
                        "roleId": "reviewer",
                        "workspaceMode": "read_only",
                        "budget": {"modelRequests": 2},
                        "deadlineMs": 300_000,
                    }),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "task.spawn".into(),
                    arguments: json!({
                        "task": "a detached sibling the school authorized",
                        "roleId": "reviewer",
                        "workspaceMode": "read_only",
                        "budget": {"modelRequests": 2},
                        "deadlineMs": 300_000,
                        "detach": true,
                    }),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::text("both children were started"),
        ]),
    );
    fixture
        .harness
        .run_once(
            fixture.identity.clone().with_turn(TURN),
            "submission:sibling-sweep",
            &json!({"text": "start two children"}),
            fixture.control(),
        )
        .await
        .expect("the turn runs");
    let child = |task_id: &str| {
        fixture
            .harness
            .store()
            .task_children(TURN)
            .expect("children")
            .into_iter()
            .find(|row| row.task_id == task_id)
            .expect("the child's durable row")
    };

    let rows = fixture
        .harness
        .store()
        .task_children(TURN)
        .expect("children");
    assert_eq!(
        rows.len(),
        2,
        "the turn started exactly two children: {rows:?}"
    );
    let plain_id = rows
        .iter()
        .find(|row| !row.detached)
        .expect("the plain sibling's row")
        .task_id
        .clone();
    let detached_id = rows
        .iter()
        .find(|row| row.detached)
        .expect("the detached sibling's row")
        .task_id
        .clone();

    // The sweep runs after the turn's terminal, on a spawned task: wait for its record with a
    // deadline rather than a sleep.
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    loop {
        let row = child(&plain_id);
        if row.state == "settled" {
            break;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "the final sweep never reaped the plain sibling: {row:?}"
        );
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    let results = fixture.harness.store().task_results(TURN).expect("results");
    let reaped = results
        .iter()
        .find(|result| result.task_id == plain_id)
        .expect("the reaped sibling has a record");
    assert_eq!(
        reaped.kind, "cancelled",
        "the plain sibling is cancelled, not left looking busy: {reaped:?}"
    );

    let kept = child(&detached_id);
    assert!(kept.detached, "the marker has to survive on the row");
    // Re-read the result rows: the kept child's record is the diagnosis if it settled, and a
    // stale read would hide the kind and summary that say *who* settled it.
    let kept_rows = fixture.harness.store().task_results(TURN).expect("results");
    let kept_result = kept_rows
        .iter()
        .find(|result| result.task_id == detached_id);
    assert!(
        !matches!(kept.state.as_str(), "settled" | "unknown"),
        "the detached child must outlive the turn's end, got {} with {kept_result:?}",
        kept.state
    );
    assert!(
        kept_result.is_none(),
        "the sweep wrote a record for the detached child: {kept_result:?}"
    );

    // The kept child still holds its connection open by design; the holder threads are bounded
    // by their own deadlines, and closing the endpoint ends the accept loop.
    reviewer.close(std::time::Duration::from_secs(30));
}

// ---------------------------------------------------------------------------
// 8. The question is the material, and the material is re-read
// ---------------------------------------------------------------------------

/// A required artifact whose digest could not be taken is `unknown` before any reviewer is
/// asked: an empty page is not a deliverable a model can verify.
///
/// Red before the fix: the request's incompleteness check only looked at truncation, so a file
/// that does not exist produced an artifact entry with no digest, the reviewer was spawned,
/// answered DONE, and the binding recorded `done`.
#[tokio::test(flavor = "multi_thread")]
async fn a_required_artifact_without_a_digest_is_unknown_and_no_reviewer_is_asked() {
    let mut reviewer = ReviewerEndpoint::answering("DONE");
    let (fixture, id) = evaluator_goal_with_criteria(
        "missing-digest",
        json!([artifact_criterion("file", "missing.txt")]),
        Some(reviewer.url()),
    );
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![ScriptedTurn::text("The report is ready.")]),
    );
    let goal = fixture
        .harness
        .run_goal(&id, fixture.identity.clone(), CancelToken::new())
        .await
        .expect("the goal run returns its record");
    assert_ne!(
        goal.status,
        GoalStatus::Completed,
        "material that cannot be read proves nothing: {goal:?}"
    );
    let parent_turn = goal.last_turn_id.clone().expect("the reviewed turn");
    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(&parent_turn)
        .expect("bindings");
    assert_eq!(bindings.len(), 1);
    assert_eq!(bindings[0].state, "settled");
    assert_eq!(bindings[0].verdict.as_deref(), Some("unknown"));
    assert!(
        fixture
            .harness
            .store()
            .task_children(&parent_turn)
            .expect("children")
            .is_empty(),
        "a required file with no digest is refused before a reviewer is started"
    );
    // The endpoint is never contacted: it served no request, and its thread is joined here.
    assert_eq!(
        reviewer.served(),
        0,
        "no reviewer is asked before the material can be read"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

/// A verdict is about the bytes the request read. When those bytes are replaced while the
/// reviewer answers, the answer is void even though the reviewer said DONE.
///
/// Red before the fix: only the binding's own two values were compared, so the verdict was
/// recorded as `done` although the artifact on disk was no longer the one the reviewer read.
#[tokio::test(flavor = "multi_thread")]
async fn a_verdict_is_void_when_the_reviewed_bytes_changed() {
    let (fixture, id) = evaluator_goal_with_criteria(
        "superseded-artifact",
        json!([artifact_criterion("file", "report.txt")]),
        None,
    );
    // The reviewer reads the artifact, replaces it, and only then answers DONE: the verdict is
    // about bytes that no longer exist by the time it lands.
    let mut reviewer = ReviewerEndpoint::answering_after("DONE", {
        let path = fixture.workspace.join("report.txt");
        move |_request: &[u8]| {
            std::fs::write(&path, b"a different report")
                .expect("the reviewed file is replaced under the reviewer");
        }
    });
    configure_reviewer(&fixture, reviewer.url());
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The report is ready."),
        ]),
    );
    let goal = fixture
        .harness
        .run_goal(&id, fixture.identity.clone(), CancelToken::new())
        .await
        .expect("the goal run returns its record");
    assert_ne!(
        goal.status,
        GoalStatus::Completed,
        "a deliverable that changed under the reviewer cannot be completed: {goal:?}"
    );
    let parent_turn = goal.last_turn_id.clone().expect("the reviewed turn");
    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(&parent_turn)
        .expect("bindings");
    assert_eq!(bindings.len(), 1);
    assert_eq!(
        bindings[0].verdict.as_deref(),
        Some("unknown"),
        "the reviewer's DONE is void once the bytes it read are gone"
    );
    let request = reviewer.next_request(std::time::Duration::from_secs(30));
    assert!(request.windows(4).any(|window| window == b"\r\n\r\n"));
    reviewer.close(std::time::Duration::from_secs(30));
}

/// A refused spawn (no reviewer role, the fish school is off, the child cap is full) is an
/// `unknown` verdict on the same durable binding a spawn would have used — so a re-entry finds
/// it instead of starting a second reviewer.
///
/// Red before the fix: the refusal wrote only a blob, left no binding, and a re-entry for the
/// same parent turn had nothing to find.
#[tokio::test(flavor = "multi_thread")]
async fn a_refused_reviewer_spawn_is_a_durable_unknown() {
    // No reviewer is configured at all: the role the evaluator asks for does not exist.
    let (fixture, id) = evaluator_goal_with_criteria(
        "spawn-refused",
        json!([artifact_criterion("file", "report.txt")]),
        None,
    );
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The report is ready."),
        ]),
    );
    let goal = fixture
        .harness
        .run_goal(&id, fixture.identity.clone(), CancelToken::new())
        .await
        .expect("the goal run returns its record");
    assert_ne!(
        goal.status,
        GoalStatus::Completed,
        "a review that never ran cannot complete the goal: {goal:?}"
    );
    let parent_turn = goal.last_turn_id.clone().expect("the reviewed turn");
    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(&parent_turn)
        .expect("bindings");
    assert_eq!(
        bindings.len(),
        1,
        "the refusal is recorded on the binding, not only in a blob"
    );
    assert_eq!(bindings[0].state, "settled");
    assert_eq!(bindings[0].verdict.as_deref(), Some("unknown"));
    assert!(
        bindings[0]
            .evidence_ref
            .as_deref()
            .is_some_and(|reference| !reference.trim().is_empty()),
        "the refusal names the record it wrote"
    );
    assert!(
        fixture
            .harness
            .store()
            .task_children(&parent_turn)
            .expect("children")
            .is_empty(),
        "a refused spawn creates no child"
    );
    // This is the tuple a re-entry looks up before spawning. Finding the first refusal is what
    // makes the second attempt of the same parent turn a no-op instead of a second reviewer.
    let found = fixture
        .harness
        .store()
        .task_evaluator_binding_for(
            &parent_turn,
            &bindings[0].goal_id,
            bindings[0].goal_revision,
            bindings[0].criterion_revision,
            &bindings[0].workspace_digest,
            &bindings[0].artifact_refs,
        )
        .expect("the binding lookup");
    assert!(
        found.is_some(),
        "a re-entry for this parent turn finds the first refusal"
    );
}

/// An old client edits `mode` and `criteria` only. Its silence must not switch the judge the
/// person chose, and an explicit `local` still does.
///
/// Red before the fix: the missing field deserialised to `local` and the whole acceptance was
/// replaced, so editing a sentence in the criteria silently moved the goal off the evaluator.
#[tokio::test]
async fn an_old_client_cannot_switch_the_judge_back_to_local() {
    let (fixture, id) = evaluator_goal_with_criteria(
        "judge-inherit",
        json!([artifact_criterion("file", "report.txt")]),
        None,
    );
    let port = pet_harness::goals::HarnessGoalPort::new(
        fixture.harness.store().clone(),
        "workspace:evaluator-e2e",
        "config:workspace:evaluator-e2e",
    );
    let stored = goal_status(&fixture, &id);
    let revision = stored["revision"].as_u64().expect("the stored revision");
    // The old client's payload: no `judge` field anywhere.
    let updated = pet_rpc::GoalPort::update(
        &port,
        &json!({
            "goalId": id,
            "expectedRevision": revision,
            "acceptance": {
                "mode": "all",
                "criteria": [artifact_criterion("file", "report.txt")],
            },
            "identity": fixture.identity.to_value(),
            "mutationId": "mutation:old-client-edit",
        }),
    )
    .expect("the edit is accepted");
    assert_eq!(updated["accepted"], true, "{updated}");
    assert_eq!(
        updated["acceptance"]["judge"], "evaluator",
        "an omitted judge inherits the stored one: {updated}"
    );
    assert_eq!(
        goal_status(&fixture, &id)["acceptance"]["judge"],
        "evaluator",
        "the stored acceptance keeps the judge it had"
    );
    let revision = goal_status(&fixture, &id)["revision"]
        .as_u64()
        .expect("the stored revision");
    let nulled = pet_rpc::GoalPort::update(
        &port,
        &json!({
            "goalId": id,
            "expectedRevision": revision,
            "acceptance": {
                "mode": "all",
                "judge": null,
                "criteria": [artifact_criterion("file", "report.txt")],
            },
            "identity": fixture.identity.to_value(),
            "mutationId": "mutation:null-judge-edit",
        }),
    )
    .expect("an explicit null inherits the stored judge");
    assert_eq!(nulled["accepted"], true, "{nulled}");
    assert_eq!(nulled["acceptance"]["judge"], "evaluator", "{nulled}");
    assert_eq!(
        goal_status(&fixture, &id)["acceptance"]["judge"],
        "evaluator",
        "null must not downgrade a stored evaluator judge"
    );
    // An explicitly stated switch is still honoured.
    let revision = goal_status(&fixture, &id)["revision"]
        .as_u64()
        .expect("the stored revision");
    let switched = pet_rpc::GoalPort::update(
        &port,
        &json!({
            "goalId": id,
            "expectedRevision": revision,
            "acceptance": {
                "mode": "all",
                "judge": "local",
                "criteria": [artifact_criterion("file", "report.txt")],
            },
            "identity": fixture.identity.to_value(),
            "mutationId": "mutation:explicit-local-edit",
        }),
    )
    .expect("the explicit switch is accepted");
    assert_eq!(
        switched["acceptance"]["judge"], "local",
        "an explicit judge is not overridden: {switched}"
    );
    let revision = goal_status(&fixture, &id)["revision"]
        .as_u64()
        .expect("the stored revision");
    let invalid = pet_rpc::GoalPort::update(
        &port,
        &json!({
            "goalId": id,
            "expectedRevision": revision,
            "acceptance": {
                "mode": "all",
                "judge": "remote",
                "criteria": [artifact_criterion("file", "report.txt")],
            },
            "identity": fixture.identity.to_value(),
            "mutationId": "mutation:invalid-judge-edit",
        }),
    );
    assert!(invalid.is_err(), "an unknown judge enum must be rejected");
    assert_eq!(
        goal_status(&fixture, &id)["acceptance"]["judge"],
        "local",
        "an invalid judge must not change the stored acceptance"
    );
}

// ---------------------------------------------------------------------------
// 9. A verdict that never comes is a stopped goal, not an endless loop
// ---------------------------------------------------------------------------

/// A reviewer that cannot run at all stops the goal on the first turn.
///
/// The school is off / the role is not configured; no later turn can change that, so buying
/// them is exactly the unbounded retry this gate removes. Red before the fix: the goal stayed
/// `active` and kept buying turns (there was no budget to stop it).
#[tokio::test(flavor = "multi_thread")]
async fn an_unavailable_reviewer_pauses_instead_of_buying_turns() {
    let (fixture, id) = evaluator_goal_without_budget(
        "reviewer-unavailable",
        json!([artifact_criterion("file", "report.txt")]),
        None,
    );
    let mut turns = Vec::new();
    for _ in 0..3 {
        turns.push(write_report_turn(&fixture));
        turns.push(ScriptedTurn::text("The report is ready."));
    }
    let fixture = with_turn_script(fixture, Script::new(turns));
    let goal = tokio::time::timeout(
        std::time::Duration::from_secs(60),
        fixture
            .harness
            .run_goal(&id, fixture.identity.clone(), CancelToken::new()),
    )
    .await
    .expect("the run stops instead of buying turns forever")
    .expect("the goal run returns its record");
    assert_eq!(
        goal.status,
        GoalStatus::Paused,
        "a reviewer that cannot run pauses the goal: {goal:?}"
    );
    assert_eq!(
        goal.consumed_turns.len(),
        1,
        "one turn is enough to learn that the reviewer cannot run: {goal:?}"
    );
    assert!(
        goal.next_action.contains("cannot run"),
        "the pause names the reviewer: {}",
        goal.next_action
    );
    assert_eq!(
        fixture.provider.call_count(),
        2,
        "one producer turn, not a retry loop"
    );
}

/// A reviewer that keeps saying CONTINUE over the same deliverable is a stagnation, not work.
///
/// The goal has no continuation budget, so the bound has to come from the stagnation rule.
/// Red before the fix: the evaluator branch returned `continue` above that rule, and the goal
/// bought turns forever.
#[tokio::test(flavor = "multi_thread")]
async fn a_reviewer_that_keeps_continuing_stops_at_the_stagnation_bound() {
    let mut reviewer = ReviewerEndpoint::answering("CONTINUE");
    let (fixture, id) = evaluator_goal_without_budget(
        "reviewer-continues",
        json!([artifact_criterion("file", "report.txt")]),
        Some(reviewer.url()),
    );
    let mut turns = Vec::new();
    for _ in 0..10 {
        turns.push(write_report_turn(&fixture));
        turns.push(ScriptedTurn::text("The report is ready."));
    }
    let fixture = with_turn_script(fixture, Script::new(turns));
    let goal = tokio::time::timeout(
        std::time::Duration::from_secs(120),
        fixture
            .harness
            .run_goal(&id, fixture.identity.clone(), CancelToken::new()),
    )
    .await
    .expect("the run stops instead of buying turns forever")
    .expect("the goal run returns its record");
    assert_eq!(
        goal.status,
        GoalStatus::Paused,
        "the stagnation rule stops the loop: {goal:?}"
    );
    assert!(
        goal.consumed_turns.len() <= 7,
        "six repeated turns is the bound, not ten: {}",
        goal.consumed_turns.len()
    );
    assert!(
        goal.next_action.contains("no progress"),
        "the pause names the repetition: {}",
        goal.next_action
    );
    assert_eq!(
        goal.last_review
            .as_ref()
            .map(|review| review.verdict.as_str()),
        Some("fail"),
        "the last verdict is on record, so a reader can see why it stopped"
    );
    assert!(reviewer.served() >= 1, "the reviewer really was asked");
    reviewer.close(std::time::Duration::from_secs(30));
}

// ---------------------------------------------------------------------------
// 10. The judge selector is visible, and a dead review is retired
// ---------------------------------------------------------------------------

/// An acceptance that names the evaluator but has no artifact or rubric says so on the card.
///
/// A `check` is executed by the engine and a `manual` criterion is a person's decision, so with
/// those alone the selector has nothing to send. Completion keeps its existing meaning (the
/// check/manual evidence decides); the card states the fact instead of displaying a judge that
/// is never asked.
#[tokio::test]
async fn an_evaluator_goal_without_review_material_says_so_on_the_card() {
    use pet_rpc::GoalPort;

    let fixture = Fixture::new("evaluator-note", Script::new(vec![]));
    let port = pet_harness::goals::HarnessGoalPort::new(
        fixture.harness.store().clone(),
        "workspace:evaluator-e2e",
        "config:workspace:evaluator-e2e",
    );
    let note = "no artifact or rubric material";
    let created = GoalPort::create(
        &port,
        &json!({
            "objective": "keep the workspace ready",
            "acceptance": {
                "mode": "all",
                "judge": "evaluator",
                "criteria": [check_criterion("gate")],
            },
            "confirmedBy": "user_clicked_continue_until_done",
            "mutationId": "create:note",
            "goalId": "goal:note",
            "budget": {"maxContinuations": 1},
            "identity": fixture.identity.to_value(),
        }),
    )
    .expect("the host creates the goal");
    assert_eq!(created["accepted"], true, "{created}");
    assert_eq!(created["acceptance"]["judge"], "evaluator");
    assert!(
        created["nextAction"]
            .as_str()
            .is_some_and(|text| text.contains(note)),
        "the card states that the selector has nothing to review: {created}"
    );
    let read = GoalPort::read(&port, &json!({"goalId": "goal:note"})).expect("read");
    assert_eq!(read["kind"], "goal.read");
    assert!(
        read["nextAction"]
            .as_str()
            .is_some_and(|text| text.contains(note)),
        "the same fact on read: {read}"
    );

    // A goal with review material carries no such note: the selector applies there.
    let with_material = GoalPort::create(
        &port,
        &json!({
            "objective": "deliver the report",
            "acceptance": {
                "mode": "all",
                "judge": "evaluator",
                "criteria": [artifact_criterion("file", "report.txt")],
            },
            "confirmedBy": "user_clicked_continue_until_done",
            "mutationId": "create:note-file",
            "goalId": "goal:note-file",
            "budget": {"maxContinuations": 1},
            "identity": fixture.identity.to_value(),
        }),
    )
    .expect("the host creates the artifact goal");
    assert_eq!(with_material["accepted"], true, "{with_material}");
    assert!(
        !with_material["nextAction"]
            .as_str()
            .unwrap_or_default()
            .contains(note),
        "a goal with material is judged by the evaluator: {with_material}"
    );
}

// ---------------------------------------------------------------------------
// 11. A verdict is about bytes, and the later reader re-reads them
// ---------------------------------------------------------------------------

/// The two entries a person's click can arrive through: the service the harness hands out, and
/// the port the card calls.
#[derive(Clone, Copy, Debug)]
enum AttestEntry {
    Service,
    Port,
}

/// A reviewed artifact rewritten inside an ignored directory voids the verdict for both later
/// readers: the attestation that would complete the goal, and the resume that would finish it
/// without buying another turn.
///
/// `target/` is excluded from the workspace walk, so the digest the record carries cannot see
/// the rewrite — the only reader that can is the one that re-reads the reviewed paths. Red
/// without `changed_materials`: `attest_manual` completed the goal on bytes the reviewer never
/// read, and `covered_on_resume` finished the same goal after a restart.
#[tokio::test(flavor = "multi_thread")]
async fn a_rewritten_reviewed_artifact_blocks_attestation_and_resume() {
    const SIGN_OFF: &str = "sign-off";
    // Two entries answer the same click: the service the harness hands out, and the port the
    // card calls. Neither may complete a goal on bytes the reviewer never read.
    for (entry, label, rewrite, completes) in [
        (AttestEntry::Service, "freshness-unchanged", false, true),
        (AttestEntry::Service, "freshness-rewritten", true, false),
        (AttestEntry::Port, "port-unchanged", false, true),
        (AttestEntry::Port, "port-rewritten", true, false),
    ] {
        let mut reviewer = ReviewerEndpoint::answering("DONE");
        let (fixture, id) = evaluator_goal_with_criteria(
            label,
            json!([
                artifact_criterion("file", "target/report.txt"),
                manual_criterion(SIGN_OFF),
            ]),
            Some(reviewer.url()),
        );
        let target = fixture.workspace.join("target");
        std::fs::create_dir_all(&target).expect("ignored directory");
        let write = ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({
                "path": target.join("report.txt"),
                "content": "report content"
            }),
            delay_ms: None,
        }]);
        let fixture = with_turn_script(
            fixture,
            Script::new(vec![
                write,
                ScriptedTurn::tool_use(vec![ScriptedToolCall {
                    name: "goal.update".into(),
                    arguments: json!({
                        "goalId": id,
                        "status": "submit_review",
                        "evidence": "audit only"
                    }),
                    delay_ms: None,
                }]),
                // The completion proposal an attestation is owed after.
                ScriptedTurn::text("The report is done."),
            ]),
        );
        let goal = tokio::time::timeout(
            std::time::Duration::from_secs(60),
            fixture
                .harness
                .run_goal(&id, fixture.identity.clone(), CancelToken::new()),
        )
        .await
        .expect("the goal run returns instead of waiting out the reviewer")
        .expect("the goal run returns its record");
        assert_eq!(
            goal.status,
            GoalStatus::WaitingReview,
            "{label}: DONE on a reviewable artifact leaves only the person's click: {goal:?}"
        );
        // The reviewer really was asked: this is a verdict about these bytes, not a synthetic
        // pass the harness wrote for itself.
        let request = reviewer.next_request(std::time::Duration::from_secs(30));
        assert!(request.windows(4).any(|window| window == b"\r\n\r\n"));

        let review = goal
            .last_review
            .clone()
            .expect("{label}: the verdict is on record");
        assert_eq!(review.verdict, EvaluatorVerdict::Pass, "{label}");
        assert!(
            review.materials.as_ref().is_some_and(|materials| materials
                .iter()
                .any(|material| material.path == "target/report.txt")),
            "{label}: the reviewed file set names the artifact the verdict is about: {review:?}"
        );
        let digest = pet_harness::goals::service::workspace_digest(&fixture.workspace)
            .expect("the workspace digest");
        assert_eq!(
            digest, review.workspace_digest,
            "{label}: the verdict is landed under this tree"
        );
        let (revision, stored) = fixture
            .harness
            .goal_service()
            .read(&id)
            .expect("the goal reads")
            .expect("the goal exists");
        assert!(
            stored.evaluator_accepted(&fixture.workspace, &digest),
            "{label}: unchanged bytes still satisfy the verdict"
        );
        let attempt = stored
            .evidence
            .iter()
            .find(|item| item.criterion_id == SIGN_OFF)
            .map(|item| item.attempt)
            .expect("{label}: the manual criterion was judged");

        if rewrite {
            std::fs::write(target.join("report.txt"), b"a different report")
                .expect("the reviewed file is replaced");
            assert_eq!(
                digest,
                pet_harness::goals::service::workspace_digest(&fixture.workspace)
                    .expect("the workspace digest"),
                "{label}: the walk ignores target/, so the digest cannot see the rewrite"
            );
            assert!(
                !stored.evaluator_accepted(&fixture.workspace, &digest),
                "{label}: the verdict is about bytes that are gone"
            );
        }

        let attested = match entry {
            // The harness's own service: no workspace injected by the test, because the
            // constructor that hands it out is what has to know which tree to re-read.
            AttestEntry::Service => fixture
                .harness
                .goal_service()
                .attest_manual(
                    &id,
                    revision,
                    SIGN_OFF,
                    &digest,
                    attempt,
                    &format!("mutation:attest-{label}"),
                )
                .expect("the harness's own service answers the click"),
            // The production entry the card calls: assembled with the harness, exactly as
            // `lib.rs` assembles it.
            AttestEntry::Port => {
                let port = pet_harness::goals::HarnessGoalPort::new(
                    fixture.harness.store().clone(),
                    "workspace:evaluator-e2e",
                    "config:workspace:evaluator-e2e",
                )
                .with_harness((*fixture.harness).clone());
                let turn = stored
                    .last_turn_id
                    .clone()
                    .expect("the reviewed turn is on record");
                let card = pet_rpc::GoalPort::attest_manual(
                    &port,
                    &json!({
                        "goalId": id,
                        "expectedRevision": revision,
                        "criterionId": SIGN_OFF,
                        "workspaceDigest": digest,
                        "attempt": attempt,
                        "confirmationText": "I accept the report",
                        "mutationId": format!("mutation:port-attest-{label}"),
                        "identity": fixture.identity.clone().with_turn(&turn).to_value(),
                    }),
                )
                .expect("the port answers the click");
                assert_eq!(
                    card["accepted"],
                    json!(true),
                    "{label}: the port accepted the click: {card}"
                );
                let (_, goal) = fixture
                    .harness
                    .goal_service()
                    .read(&id)
                    .expect("the goal reads")
                    .expect("the goal exists");
                goal
            }
        };
        assert_eq!(
            attested.status == GoalStatus::Completed,
            completes,
            "{label}/{entry:?}: {}",
            attested.next_action
        );
        if completes {
            // Resume asks the same question once more: a record may only finish on the bytes
            // its verdict vouched for.
            assert!(
                attested.covered_on_resume(&fixture.workspace, &digest),
                "{label}/{entry:?}: the coverage and the verdict are both in"
            );
            std::fs::write(target.join("report.txt"), b"a different report")
                .expect("the reviewed file is replaced");
            assert_eq!(
                digest,
                pet_harness::goals::service::workspace_digest(&fixture.workspace)
                    .expect("the workspace digest"),
                "{label}/{entry:?}: the rewrite under target/ is invisible to the walk"
            );
            assert!(
                attested.acceptance.covered_on_resume(
                    &attested.evidence,
                    attested.revision,
                    &digest
                ),
                "{label}/{entry:?}: coverage alone still holds"
            );
            assert!(
                !attested.covered_on_resume(&fixture.workspace, &digest),
                "{label}/{entry:?}: resume re-reads the reviewed files and refuses moved bytes"
            );
        } else {
            assert_eq!(
                attested.status,
                GoalStatus::WaitingReview,
                "{label}/{entry:?}: the refused click leaves the goal waiting: {}",
                attested.next_action
            );
            assert!(
                attested.next_action.contains("independent evaluator"),
                "{label}/{entry:?}: the record names the missing proof: {}",
                attested.next_action
            );
        }
        reviewer.close(std::time::Duration::from_secs(30));
    }
}

// ---------------------------------------------------------------------------
// 12. A stop that names the turn behind a review nobody asked for
// ---------------------------------------------------------------------------

/// Waits until the stop's own save lands. The stop is acknowledged before the turn finishes its
/// review, so a fixed sleep would be a guess about scheduling instead of an observation.
async fn wait_for_goal_status(fixture: &Fixture, id: &str, wanted: &str) -> Value {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(60);
    loop {
        let card = goal_status(fixture, id);
        if card["status"] == wanted {
            return card;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "the goal never reached {wanted}: {card}"
        );
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
}

/// Waits until the review's one reviewer child is out of `running`. The child's cancellation is
/// settled through the task service, which is asynchronous; "it is gone" is checked with a
/// deadline instead of assumed, and the row is required to exist so an absent child cannot be
/// read as a stopped one.
async fn wait_for_reviewer_to_stop(fixture: &Fixture, turn: &str) {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    loop {
        let children = fixture
            .harness
            .store()
            .task_children(turn)
            .expect("children");
        assert_eq!(children.len(), 1, "the review had exactly one child");
        if children[0].state != "running" {
            return;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "the reviewer outlived the stop: {children:?}"
        );
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
}

/// A goal **conversation** continuation auto-reviews a turn the producer never submitted, and a
/// stop that names that turn through the product's own cancel port reaches the review.
///
/// The continuation's stop semantics are the page's own: the goal pauses (a person can continue
/// that page), the review settles `unknown`, no pass is left behind, and the reviewer child is
/// gone. The stop is issued while the reviewer is still waiting — the barrier is the reviewer's
/// own request, so "in flight" is a fact, not a timing assumption.
#[tokio::test(flavor = "multi_thread")]
async fn a_named_stop_ends_a_conversation_review_the_producer_never_submitted() {
    let mut reviewer = ReviewerEndpoint::holding();
    let (fixture, id) = evaluator_goal_with_criteria(
        "conversation-review-stop",
        json!([artifact_criterion("file", "report.txt")]),
        Some(reviewer.url()),
    );
    // The continuation writes the artifact and answers; it never calls `goal.update`, so the
    // review can only exist because the goal was handed to the evaluator.
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![write, ScriptedTurn::text("The report is ready.")]),
    );
    let (revision, _) = fixture
        .harness
        .goal_service()
        .read(&id)
        .expect("the goal reads")
        .expect("the goal exists");
    let identity = fixture.harness.instance_identity();
    let submission = "submission:conversation-review-stop";
    let payload = json!({
        "text": "continue the goal",
        "sourceKind": "ui",
        "goalContinuation": {"goalId": id.clone(), "expectedRevision": revision},
    });
    // The two calls `session.submit` makes, in the order the RPC server makes them.
    let accepted = pet_rpc::Backend::accept(
        fixture.harness.as_ref(),
        &identity,
        submission,
        &payload,
        None,
    )
    .expect("the continuation submission is accepted");
    let turn_id = pet_rpc::Backend::start_turn(
        fixture.harness.as_ref(),
        &identity,
        accepted.receipt(),
        submission,
        &payload,
    )
    .expect("the continuation turn starts")
    .expect("the continuation names its turn");

    reviewer.next_request(std::time::Duration::from_secs(60));

    let stop = pet_rpc::Backend::cancel(
        fixture.harness.as_ref(),
        &identity,
        Some(turn_id.as_str()),
        "user_stop",
    )
    .expect("the stop names the turn whose review is in flight");
    assert_eq!(
        stop.turn_id, turn_id,
        "the ack names the turn the caller stopped, not a lookup"
    );
    assert!(
        stop.ack_sequence >= 1,
        "the ack carries a sequence: {stop:?}"
    );

    let card = wait_for_goal_status(&fixture, &id, "paused").await;
    assert_eq!(
        card["status"], "paused",
        "the continuation pauses rather than cancels: {card}"
    );
    assert_ne!(
        card["status"], "completed",
        "a stopped review cannot complete the goal: {card}"
    );
    assert!(
        card.get("lastReview")
            .is_none_or(|review| review.is_null() || review["verdict"] != "pass"),
        "no PASS was recorded for a stopped review: {card}"
    );

    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(&turn_id)
        .expect("bindings");
    assert_eq!(
        bindings.len(),
        1,
        "the producer's silence still got exactly one review"
    );
    assert_eq!(
        bindings[0].state, "settled",
        "the stopped review is settled, not left pending for a late answer"
    );
    assert_eq!(
        bindings[0].verdict.as_deref(),
        Some("unknown"),
        "a stopped review is unknown, never a late pass"
    );
    assert_eq!(bindings[0].goal_id, id);
    // The reviewed turn is the turn the stop named, as the goal's own record spells it.
    assert_eq!(
        card["continuationAttempts"]
            .as_array()
            .and_then(|attempts| attempts.last())
            .and_then(|attempt| attempt["turnId"].as_str()),
        Some(turn_id.as_str()),
        "the goal recorded the turn the stop named: {card}"
    );

    wait_for_reviewer_to_stop(&fixture, &turn_id).await;
    reviewer.close(std::time::Duration::from_secs(30));
}

/// A scheduler window delivery (`goal.submitWindow`) auto-reviews too, and the same named stop
/// ends that review. This entry's stop semantics are the runner's: the goal is cancelled, not
/// paused — and the review settles `unknown` with no pass, its reviewer child gone.
#[tokio::test(flavor = "multi_thread")]
async fn a_named_stop_ends_a_window_delivery_s_review() {
    let mut reviewer = ReviewerEndpoint::holding();
    let (fixture, id) = evaluator_goal_with_criteria(
        "window-review-stop",
        json!([artifact_criterion("file", "report.txt")]),
        Some(reviewer.url()),
    );
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![write, ScriptedTurn::text("The report is ready.")]),
    );
    let identity = fixture.harness.instance_identity();
    let port = pet_harness::goals::HarnessGoalPort::new(
        fixture.harness.store().clone(),
        "workspace:evaluator-e2e",
        "config:workspace:evaluator-e2e",
    )
    .with_harness(fixture.harness.as_ref().clone());
    // The window names the session it serves: the scheduler's delivery for this conversation,
    // not a synthetic branch of its own.
    let accepted = pet_rpc::GoalPort::submit_window(
        &port,
        &json!({
            "goalId": id.clone(),
            "windowKey": "2026-12-13T01-00",
            "identity": identity.to_value(),
        }),
    )
    .await
    .expect("the window delivery is answered");
    assert_eq!(accepted["delivery"], "accepted", "{accepted}");
    assert_eq!(accepted["status"], "active", "{accepted}");
    // The delivered window recorded its turn before the receipt was sent, so the stop can name
    // the turn the window actually bought.
    let delivered = goal_status(&fixture, &id);
    let turn_id = delivered["continuationAttempts"]
        .as_array()
        .and_then(|attempts| attempts.last())
        .and_then(|attempt| attempt["turnId"].as_str())
        .expect("the delivered window recorded its turn")
        .to_string();

    reviewer.next_request(std::time::Duration::from_secs(60));

    let stop = pet_rpc::Backend::cancel(
        fixture.harness.as_ref(),
        &identity,
        Some(turn_id.as_str()),
        "user_stop",
    )
    .expect("the stop names the window's own turn");
    assert_eq!(
        stop.turn_id, turn_id,
        "the ack names the turn the caller stopped, not a lookup"
    );

    let card = wait_for_goal_status(&fixture, &id, "cancelled").await;
    assert_eq!(
        card["status"], "cancelled",
        "the window entry stops by cancelling, not by pausing: {card}"
    );
    assert_ne!(
        card["status"], "completed",
        "a stopped window cannot complete the goal: {card}"
    );
    assert!(
        card.get("lastReview")
            .is_none_or(|review| review.is_null() || review["verdict"] != "pass"),
        "no PASS was recorded for a stopped review: {card}"
    );

    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(&turn_id)
        .expect("bindings");
    assert_eq!(
        bindings.len(),
        1,
        "the window's silence still got exactly one review"
    );
    assert_eq!(bindings[0].state, "settled");
    assert_eq!(
        bindings[0].verdict.as_deref(),
        Some("unknown"),
        "a stopped review is unknown, never a late pass"
    );
    assert_eq!(bindings[0].goal_id, id);

    wait_for_reviewer_to_stop(&fixture, &turn_id).await;
    reviewer.close(std::time::Duration::from_secs(30));
}

// ---------------------------------------------------------------------------
// 12. A rubric-only goal with no budget: the bound is the stagnation rule
// ---------------------------------------------------------------------------

/// A rubric is the only material, so the goal can never look "covered": every non-pass verdict
/// leaves the criterion uncovered and the turn loop has to stop on repetition alone.
///
/// Each round rewrites the same bytes and asks the same question, so the progress key (rubric
/// digests plus verdict — never the workspace digest, which carries modification times) really
/// does repeat. The bound is asserted as a number, and so is the number of reviewer calls: a
/// loop that stopped early would answer a different question, and one that never stopped would
/// hang the test rather than pass it.
#[tokio::test(flavor = "multi_thread")]
async fn a_rubric_only_goal_stops_at_the_stagnation_bound_for_every_refusal() {
    use pet_harness::goals::fold::DEFAULT_STAGNATION_TURNS;

    let rubric = b"The report must state what was delivered and why.";
    let digest = sha256_digest(rubric);
    // Six repeated states plus the turn that observes the sixth repetition.
    let bound = DEFAULT_STAGNATION_TURNS + 1;
    for (label, answer) in [
        ("rubric-continue", "CONTINUE"),
        ("rubric-blocked", "BLOCKED"),
    ] {
        let mut reviewer = ReviewerEndpoint::answering(answer);
        let (fixture, id) = evaluator_goal_without_budget(
            label,
            json!([rubric_criterion(
                "quality",
                &format!("blob:{digest}"),
                &digest
            )]),
            Some(reviewer.url()),
        );
        fixture
            .harness
            .store()
            .put_blob(rubric)
            .expect("the pinned rubric is durable");
        let mut turns = Vec::new();
        for _ in 0..bound + 2 {
            // The same bytes every round: nothing the producer does moves the judged subject.
            turns.push(write_report_turn(&fixture));
            turns.push(ScriptedTurn::text("The report is ready."));
        }
        let fixture = with_turn_script(fixture, Script::new(turns));
        let goal = tokio::time::timeout(
            std::time::Duration::from_secs(120),
            fixture
                .harness
                .run_goal(&id, fixture.identity.clone(), CancelToken::new()),
        )
        .await
        .expect("the run stops instead of buying turns forever")
        .expect("the goal run returns its record");
        assert_eq!(
            goal.status,
            GoalStatus::Paused,
            "{label}: a repeated {answer} over the same material pauses: {goal:?}"
        );
        assert_eq!(
            goal.consumed_turns.len() as u64,
            bound,
            "{label}: the bound is the stagnation window, measured in real turns: {goal:?}"
        );
        assert!(
            goal.next_action.contains("no progress"),
            "{label}: the pause names the repetition: {}",
            goal.next_action
        );
        assert_eq!(
            reviewer.served() as u64,
            bound,
            "{label}: the reviewer was asked exactly once per turn, no retries"
        );
        reviewer.close(std::time::Duration::from_secs(30));
    }
}

/// The same rubric-only goal with no reviewer configured at all: the first turn learns that the
/// verdict the acceptance requires can never arrive, so it is the last turn bought.
///
/// The goal can never look covered — a required rubric is only covered by the verdict — so the
/// pause has to come from `reviewer_unavailable` alone, not from the stagnation window. Red
/// before the fix: this pause sat under `acceptance_covered` and the goal spent all seven
/// turns of the stagnation bound before stopping.
#[tokio::test(flavor = "multi_thread")]
async fn a_rubric_only_goal_without_a_reviewer_pauses_on_the_first_turn() {
    let rubric = b"The report must state what was delivered and why.";
    let digest = sha256_digest(rubric);
    let (fixture, id) = evaluator_goal_without_budget(
        "rubric-no-reviewer",
        json!([rubric_criterion(
            "quality",
            &format!("blob:{digest}"),
            &digest
        )]),
        None,
    );
    fixture
        .harness
        .store()
        .put_blob(rubric)
        .expect("the pinned rubric is durable");
    let mut turns = Vec::new();
    for _ in 0..3 {
        turns.push(write_report_turn(&fixture));
        turns.push(ScriptedTurn::text("The report is ready."));
    }
    let fixture = with_turn_script(fixture, Script::new(turns));
    let goal = tokio::time::timeout(
        std::time::Duration::from_secs(120),
        fixture
            .harness
            .run_goal(&id, fixture.identity.clone(), CancelToken::new()),
    )
    .await
    .expect("the run stops instead of buying turns forever")
    .expect("the goal run returns its record");
    assert_eq!(
        goal.status,
        GoalStatus::Paused,
        "a reviewer that cannot run is a stop, not a stall to measure: {goal:?}"
    );
    assert_eq!(
        goal.consumed_turns.len(),
        1,
        "one turn is enough to learn that no verdict can arrive: {goal:?}"
    );
    assert!(
        goal.next_action.contains("cannot run"),
        "the pause names the missing reviewer: {}",
        goal.next_action
    );
    assert!(
        fixture
            .harness
            .store()
            .task_children(goal.last_turn_id.as_deref().unwrap_or_default())
            .expect("children")
            .is_empty(),
        "no reviewer child was ever started"
    );
}

/// A required artifact that never appears, while an unrelated file is rewritten every round.
///
/// The workspace digest moves on every round (content and modification time), so a loop keyed
/// on it would look like progress forever. The reviewed material is the missing artifact, which
/// does not move, so the repetition is visible and the goal pauses at the same bound. No
/// reviewer is asked: the required artifact has no digest to show.
#[tokio::test(flavor = "multi_thread")]
async fn a_missing_required_artifact_bounds_the_turns_even_as_other_files_change() {
    use pet_harness::goals::fold::DEFAULT_STAGNATION_TURNS;

    let bound = DEFAULT_STAGNATION_TURNS + 1;
    // The endpoint is configured on purpose: the assertion below is that it is never contacted.
    let mut reviewer = ReviewerEndpoint::answering("DONE");
    let (fixture, id) = evaluator_goal_without_budget(
        "artifact-never-appears",
        json!([artifact_criterion("file", "report.txt")]),
        Some(reviewer.url()),
    );
    let notes = fixture.workspace.join("notes.txt");
    let mut turns = Vec::new();
    for round in 0..bound + 2 {
        turns.push(ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            // Unrelated to the criterion, and different every round: the tree digest moves,
            // the judged material does not.
            arguments: json!({"path": notes, "content": format!("notes round {round}")}),
            delay_ms: None,
        }]));
        turns.push(ScriptedTurn::text("The report is ready."));
    }
    let fixture = with_turn_script(fixture, Script::new(turns));
    let goal = tokio::time::timeout(
        std::time::Duration::from_secs(120),
        fixture
            .harness
            .run_goal(&id, fixture.identity.clone(), CancelToken::new()),
    )
    .await
    .expect("the run stops instead of buying turns forever")
    .expect("the goal run returns its record");
    assert_eq!(
        goal.status,
        GoalStatus::Paused,
        "a deliverable that never appears cannot buy turns forever: {goal:?}"
    );
    assert_eq!(
        goal.consumed_turns.len() as u64,
        bound,
        "the bound is the stagnation window: {goal:?}"
    );
    assert!(
        goal.next_action.contains("no progress"),
        "the pause names the repetition: {}",
        goal.next_action
    );
    assert_eq!(
        reviewer.served(),
        0,
        "a required artifact with no digest is never shown to a reviewer"
    );
    assert!(!fixture.workspace.join("report.txt").exists());
    reviewer.close(std::time::Duration::from_secs(30));
}

// ---------------------------------------------------------------------------
// 13. A reviewer that can never run stops a mixed acceptance on the first turn
// ---------------------------------------------------------------------------

/// A required rubric and a required artifact, no reviewer at all, and an artifact whose bytes
/// change every round: the goal must still stop after one turn.
///
/// Red before the fix, for two reasons that had to be fixed together: the
/// `reviewer_unavailable` pause sat under `acceptance_covered`, which a required rubric never
/// reaches without the verdict, and the review's progress key carried the churning artifact's
/// digest, so the stagnation window could never fill either. Together they bought turns
/// forever.
#[tokio::test(flavor = "multi_thread")]
async fn an_unavailable_reviewer_pauses_a_mixed_acceptance_that_never_looks_covered() {
    use pet_harness::goals::fold::DEFAULT_STAGNATION_TURNS;

    let rubric = b"The report must state what was delivered and why.";
    let digest = sha256_digest(rubric);
    let (fixture, id) = evaluator_goal_without_budget(
        "reviewer-unavailable-mixed",
        json!([
            artifact_criterion("file", "report.txt"),
            rubric_criterion("quality", &format!("blob:{digest}"), &digest),
        ]),
        None,
    );
    fixture
        .harness
        .store()
        .put_blob(rubric)
        .expect("the pinned rubric is durable");
    let mut turns = Vec::new();
    for round in 0..DEFAULT_STAGNATION_TURNS as usize + 3 {
        turns.push(rewriting_report_turn(&fixture, round));
        turns.push(ScriptedTurn::text("The report is ready."));
    }
    let fixture = with_turn_script(fixture, Script::new(turns));
    let goal = tokio::time::timeout(
        std::time::Duration::from_secs(120),
        fixture
            .harness
            .run_goal(&id, fixture.identity.clone(), CancelToken::new()),
    )
    .await
    .expect("the run stops instead of buying turns forever")
    .expect("the goal run returns its record");
    assert_eq!(
        goal.status,
        GoalStatus::Paused,
        "a reviewer that cannot run pauses regardless of acceptance coverage: {goal:?}"
    );
    assert_eq!(
        goal.consumed_turns.len(),
        1,
        "one turn is enough to learn that the verdict can never arrive: {goal:?}"
    );
    assert!(
        goal.next_action.contains("cannot run"),
        "the pause names the reviewer rather than the repetition: {}",
        goal.next_action
    );
    assert!(
        goal.uncovered.contains(&"quality".to_string()),
        "the rubric is the criterion no turn can prove without a verdict: {goal:?}"
    );
}

/// Two declared artifacts, one that never appears and one rewritten every round: the stall is
/// the missing file, and the other file's churn must not hide it.
///
/// The reviewer is live and keeps saying CONTINUE, so this is the stagnation rule, not the
/// unavailable-reviewer pause. The missing artifact has no digest, so the review can never be
/// shown to a reviewer at all — `served` counts zero requests while the bound is still reached.
#[tokio::test(flavor = "multi_thread")]
async fn a_missing_artifact_stalls_while_another_declared_artifact_changes() {
    use pet_harness::goals::fold::DEFAULT_STAGNATION_TURNS;

    let bound = DEFAULT_STAGNATION_TURNS + 1;
    let mut reviewer = ReviewerEndpoint::answering("CONTINUE");
    let (fixture, id) = evaluator_goal_without_budget(
        "artifact-missing-other-changes",
        json!([
            artifact_criterion("missing", "report.txt"),
            artifact_criterion("churn", "log.txt"),
        ]),
        Some(reviewer.url()),
    );
    let log = fixture.workspace.join("log.txt");
    let mut turns = Vec::new();
    for round in 0..bound + 2 {
        turns.push(ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            // A declared artifact, different every round: its criterion is covered, so its
            // digest cannot be part of the question that is still open.
            arguments: json!({"path": log, "content": format!("log round {round}")}),
            delay_ms: None,
        }]));
        turns.push(ScriptedTurn::text("The report is ready."));
    }
    let fixture = with_turn_script(fixture, Script::new(turns));
    let goal = tokio::time::timeout(
        std::time::Duration::from_secs(120),
        fixture
            .harness
            .run_goal(&id, fixture.identity.clone(), CancelToken::new()),
    )
    .await
    .expect("the run stops instead of buying turns forever")
    .expect("the goal run returns its record");
    assert_eq!(
        goal.status,
        GoalStatus::Paused,
        "a missing deliverable cannot be masked by another file moving: {goal:?}"
    );
    assert_eq!(
        goal.consumed_turns.len() as u64,
        bound,
        "the bound is the stagnation window, measured in real turns: {goal:?}"
    );
    assert!(
        goal.next_action.contains("no progress"),
        "the pause names the repetition: {}",
        goal.next_action
    );
    assert_eq!(
        goal.uncovered,
        vec!["missing".to_string()],
        "the churning artifact is covered; the missing one is the only owed criterion: {goal:?}"
    );
    assert_eq!(
        reviewer.served(),
        0,
        "a required artifact with no digest is never shown to a reviewer"
    );
    assert!(!fixture.workspace.join("report.txt").exists());
    reviewer.close(std::time::Duration::from_secs(30));
}

// ---------------------------------------------------------------------------
// 14. Startup recovery: a crashed review is retired, a live one is not
// ---------------------------------------------------------------------------

/// A durable child row in the shape a spawn leaves behind.
fn child_row(
    task_id: &str,
    parent_turn_id: &str,
    parent_session_id: &str,
) -> pet_store::TaskChildRow {
    pet_store::TaskChildRow {
        task_id: task_id.to_string(),
        parent_turn_id: parent_turn_id.to_string(),
        parent_session_id: parent_session_id.to_string(),
        child_session_id: format!("{parent_session_id}::{task_id}"),
        workspace_mode: "read_only".to_string(),
        allowed_paths: Vec::new(),
        reserved_requests: 1,
        state: "running".to_string(),
        created_at: pet_kernel::time::now_rfc3339_millis(),
        updated_at: pet_kernel::time::now_rfc3339_millis(),
        role_id: Some("reviewer".to_string()),
        role_name: None,
        role_kind: Some("reviewer".to_string()),
        role_model_connection_id: None,
        role_model_id: None,
        model_provider: None,
        model_connection_id: None,
        model_id: None,
        model_protocol: None,
        config_revision: None,
        brief: None,
        exec_snapshot: None,
        wall_clock_ms: None,
        tool_time_ms: None,
        detached: false,
        origin: None,
    }
}

fn evaluator_binding(
    task_id: &str,
    parent_turn_id: &str,
    goal_id: &str,
) -> pet_store::tasks::EvaluatorBinding {
    pet_store::tasks::EvaluatorBinding {
        task_id: task_id.to_string(),
        parent_turn_id: parent_turn_id.to_string(),
        goal_id: goal_id.to_string(),
        goal_revision: 1,
        criterion_revision: 1,
        workspace_digest: "sha256:tree".into(),
        artifact_refs: vec!["sha256:artifact".into()],
    }
}

fn recovery_config(root: &Path, workspace: &Path) -> HarnessConfig {
    let mut config = HarnessConfig::new(root, workspace);
    config.profile_id = "profile:evaluator-e2e".into();
    config.workspace_id = "workspace:evaluator-e2e".into();
    config.fish_auto_review = false;
    config
}

/// A review whose writer died is retired on the next open, and the retirement is provable: the
/// reviewer child row this open settles is exactly the one the binding named.
///
/// The row is `running` with no result, which is the shape a killed reviewer leaves. The
/// restart's own reconcile pass settles it as `unknown`, and only *then* does the binding
/// become `unknown` — a binding with no orphaned writer is not this pass's business.
#[tokio::test]
async fn a_crash_pending_review_is_retired_on_restart_and_a_late_answer_is_refused() {
    use pet_store::tasks::{EvaluatorSettleOutcome, EvaluatorSettlement};

    let root = temp_root("retire-crash-pending");
    let workspace = root.join("workspace");
    let config = recovery_config(&root, &workspace);
    let harness = Harness::open(config.clone()).expect("the harness opens");
    let session = harness.instance_identity().session_id.clone();
    {
        let store = harness.store();
        store
            .task_record_spawn(child_row("evaluator:crash", "turn:crash", &session))
            .expect("the crashed reviewer row is durable");
        store
            .task_record_evaluator_binding(evaluator_binding(
                "evaluator:crash",
                "turn:crash",
                "goal:crash",
            ))
            .expect("the pending binding is recorded");
        // A verdict that really was recorded is another turn's business: the retirement pass
        // names orphaned task ids, so a settled row must survive the open untouched.
        let settled = evaluator_binding("evaluator:settled", "turn:settled", "goal:settled");
        store
            .task_record_evaluator_binding(settled.clone())
            .expect("the settled binding is recorded");
        store
            .task_settle_evaluator(EvaluatorSettlement {
                task_id: settled.task_id,
                parent_turn_id: settled.parent_turn_id,
                goal_id: settled.goal_id,
                goal_revision: settled.goal_revision,
                criterion_revision: settled.criterion_revision,
                workspace_digest: settled.workspace_digest,
                artifact_refs: settled.artifact_refs,
                verdict: "done".into(),
                evidence_ref: "blob:done".into(),
            })
            .expect("the settled verdict is written");
    }
    drop(harness);

    let reopened = Harness::open(config).expect("the restarted harness opens");
    let rows = reopened
        .store()
        .task_evaluator_bindings("turn:crash")
        .expect("bindings");
    assert_eq!(rows.len(), 1);
    assert_eq!(
        rows[0].state, "unknown",
        "the binding whose reviewer died is retired, not left pending"
    );
    assert_eq!(
        rows[0].verdict.as_deref(),
        Some("unknown"),
        "the restart never invents a pass"
    );
    let children = reopened
        .store()
        .task_children("turn:crash")
        .expect("children");
    assert_eq!(children.len(), 1);
    assert_eq!(
        children[0].state, "unknown",
        "the orphaned reviewer row is what this open settled, and it says so"
    );
    let settled = reopened
        .store()
        .task_evaluator_bindings("turn:settled")
        .expect("bindings");
    assert_eq!(settled.len(), 1);
    assert_eq!(
        settled[0].verdict.as_deref(),
        Some("done"),
        "a recorded verdict survives the restart untouched"
    );
    assert_eq!(settled[0].evidence_ref.as_deref(), Some("blob:done"));

    // A late answer for the retired binding is refused: retirement is not a race it can win.
    let late = reopened
        .store()
        .task_settle_evaluator(EvaluatorSettlement {
            task_id: rows[0].task_id.clone(),
            parent_turn_id: rows[0].parent_turn_id.clone(),
            goal_id: rows[0].goal_id.clone(),
            goal_revision: rows[0].goal_revision,
            criterion_revision: rows[0].criterion_revision,
            workspace_digest: rows[0].workspace_digest.clone(),
            artifact_refs: rows[0].artifact_refs.clone(),
            verdict: "done".into(),
            evidence_ref: "blob:late".into(),
        })
        .expect("the settle attempt is answered");
    assert!(
        matches!(late, EvaluatorSettleOutcome::Mismatch),
        "a retired binding refuses a late verdict, got {late:?}"
    );
}

/// A review still owned by a live harness is not retired by anything short of that harness
/// ending.
///
/// The single-writer lease is what makes this true, so the test drives the two real entries a
/// second writer would use: a second `Harness::open` in this process, and the `doctor` CLI in
/// another process. Both are refused with `lease_held`, and the pending binding and its running
/// child are untouched afterwards — the second entry never reaches the retirement pass at all.
#[tokio::test]
async fn a_live_review_is_not_retired_by_a_second_writer_the_lease_refuses() {
    let root = temp_root("retire-live-pending");
    let workspace = root.join("workspace");
    let config = recovery_config(&root, &workspace);
    let harness = Harness::open(config.clone()).expect("the harness opens");
    let session = harness.instance_identity().session_id.clone();
    {
        let store = harness.store();
        store
            .task_record_spawn(child_row("evaluator:live", "turn:live", &session))
            .expect("the live reviewer row is durable");
        store
            .task_record_evaluator_binding(evaluator_binding(
                "evaluator:live",
                "turn:live",
                "goal:live",
            ))
            .expect("the live binding is recorded");
    }

    // A second instance in this process: the lease, not a pid probe, refuses it.
    let refused = match Harness::open(config.clone()) {
        Ok(_) => panic!("one writer per store"),
        Err(error) => error,
    };
    assert!(
        matches!(refused, pet_store::StoreError::LeaseHeld { .. }),
        "the refusal names the lease: {refused:?}"
    );

    // `doctor` opens the harness too, so while the first is alive it must be refused as well.
    let output = std::process::Command::new(env!("CARGO_BIN_EXE_pet-harness"))
        .arg("doctor")
        .arg("--root")
        .arg(&root)
        .arg("--workspace")
        .arg(&workspace)
        .output()
        .expect("run `pet-harness doctor`");
    let text = String::from_utf8_lossy(&output.stdout);
    let report: Value = serde_json::from_str(&text)
        .unwrap_or_else(|error| panic!("doctor prints one JSON object ({error}): {text}"));
    assert_eq!(report["ok"], false, "{report}");
    assert_eq!(report["code"], "lease_held", "{report}");
    assert!(
        report["detail"]
            .as_str()
            .is_some_and(|detail| detail.contains("lease held by")),
        "the refusal names the holder: {report}"
    );
    assert!(
        !output.status.success(),
        "a refused doctor does not report health: {report}"
    );

    // Neither entry retired anything: the review is still owned by the live harness.
    let rows = harness
        .store()
        .task_evaluator_bindings("turn:live")
        .expect("bindings");
    assert_eq!(rows.len(), 1);
    assert_eq!(
        rows[0].state, "pending",
        "a second writer must not retire a review it does not own"
    );
    assert_eq!(rows[0].verdict, None);
    let children = harness
        .store()
        .task_children("turn:live")
        .expect("children");
    assert_eq!(children.len(), 1);
    assert_eq!(
        children[0].state, "running",
        "the reviewer the live harness owns keeps running"
    );
}

// ---------------------------------------------------------------------------
// 14. A required check is executed by the ordinary turn, and it decides
// ---------------------------------------------------------------------------

/// A check that proves it ran by leaving a file outside the workspace, and exits as told.
///
/// The flag lives outside the workspace on purpose: a check that writes into the tree it is
/// measuring moves the digest it is recorded under.
fn proving_check_criterion(id: &str, flag: &Path, green: bool) -> Value {
    let flag = flag.to_string_lossy().replace('\\', "/");
    let exit = if green { 0 } else { 1 };
    let command = if cfg!(windows) {
        json!([
            "C:/Windows/System32/cmd.exe",
            "/D",
            "/C",
            format!("echo x>{flag} & exit {exit}")
        ])
    } else {
        json!(["/bin/sh", "-c", format!("echo x > {flag}; exit {exit}")])
    };
    json!({
        "id": id,
        "statement": "the gate holds",
        "required": true,
        "kind": "check",
        "independence": "machine",
        "evidence": {
            "command": command,
            "cwd": ".",
            "timeoutMs": 30000,
            "maxOutputBytes": 4096,
            "expectedExit": 0
        }
    })
}

/// An ordinary turn whose goal was created earlier with the caller's criteria, judged by the
/// evaluator, so a `DONE` review really is part of the picture.
fn ordinary_turn_goal_with_criteria(
    label: &str,
    criteria: Value,
    reviewer_endpoint: Option<&str>,
) -> (Fixture, String) {
    let fixture = Fixture::new(label, Script::new(vec![]));
    if let Some(endpoint) = reviewer_endpoint {
        configure_reviewer(&fixture, endpoint);
    }
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({
        "mode": "all",
        "judge": "evaluator",
        "criteria": criteria,
    }))
    .expect("acceptance");
    let mut record = goal_record(acceptance);
    record.goal_id = format!("goal:{label}");
    record.workspace_id = "workspace:evaluator-e2e".into();
    record.created_by = Some(pet_harness::goals::fold::GoalCreator::Model);
    fixture
        .harness
        .goal_service()
        .save(record, None, &format!("create:{label}"))
        .expect("the goal is saved");
    (fixture, format!("goal:{label}"))
}

/// A required check is a command the turn really runs: green completes with the reviewer's
/// `DONE`, red leaves the goal open even though the reviewer said `DONE`.
///
/// The flag file is the proof of execution: without it "the check passed" could be a default.
#[tokio::test(flavor = "multi_thread")]
async fn a_required_check_is_executed_by_the_ordinary_turn_and_decides_completion() {
    for (label, green) in [("check-green", true), ("check-red", false)] {
        let mut reviewer = ReviewerEndpoint::answering("DONE");
        // Its own label: the fixture below creates its own temp root, and two roots under the
        // same label can collide inside one millisecond and delete each other.
        let flag = temp_root(&format!("{label}-flag")).join("check.ran");
        let (fixture, id) = ordinary_turn_goal_with_criteria(
            label,
            json!([
                artifact_criterion("file", "report.txt"),
                proving_check_criterion("gate", &flag, green)
            ]),
            Some(reviewer.url()),
        );
        let write = write_report_turn(&fixture);
        let fixture = with_turn_script(
            fixture,
            Script::new(vec![
                write,
                ScriptedTurn::tool_use(vec![ScriptedToolCall {
                    name: "goal.update".into(),
                    arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                    delay_ms: None,
                }]),
                ScriptedTurn::text("The report is ready."),
            ]),
        );
        tokio::time::timeout(
            std::time::Duration::from_secs(60),
            fixture.harness.run_once(
                fixture.identity.clone().with_turn("turn:check"),
                "submission:check",
                &json!({"text": "finish the goal"}),
                ordinary_turn_control(),
            ),
        )
        .await
        .expect("the ordinary turn returns")
        .expect("the turn runs");

        let request = reviewer.next_request(std::time::Duration::from_secs(30));
        assert!(
            request.windows(4).any(|window| window == b"\r\n\r\n"),
            "{label}: the reviewer was asked, so DONE is part of the picture"
        );
        assert!(
            flag.exists(),
            "{label}: the required check really executed its command"
        );
        let card = goal_status(&fixture, &id);
        let gate = card["evidence"]
            .as_array()
            .and_then(|rows| rows.iter().find(|row| row["criterionId"] == "gate"))
            .unwrap_or_else(|| panic!("{label}: the check's evidence is recorded: {card}"));
        assert_eq!(gate["passed"], green, "{label}: {card}");
        assert_eq!(
            card["status"] == "completed",
            green,
            "{label}: completion follows the required check, not the reviewer's DONE: {card}"
        );
        if !green {
            let artifact = card["evidence"]
                .as_array()
                .and_then(|rows| rows.iter().find(|row| row["criterionId"] == "file"))
                .expect("the artifact evidence");
            assert_eq!(
                artifact["passed"], true,
                "{label}: the artifact is fine; the red check is what holds the goal open"
            );
            // The reviewer really did say DONE; the red check is the only reason that verdict
            // does not complete the goal, and the card keeps both facts visible.
            assert_eq!(
                card["lastReview"]["verdict"], "pass",
                "{label}: the reviewer said DONE, so the check is what holds the goal open: {card}"
            );
        }
        reviewer.close(std::time::Duration::from_secs(30));
    }
}

// ---------------------------------------------------------------------------
// 15. The reviewer request labels its two digests correctly
// ---------------------------------------------------------------------------

/// The value after a `label` in the reviewer's prompt, as it travels in the HTTP body (JSON
/// escapes newlines, so the token ends at a backslash, a newline or a space).
fn labeled_value(prompt: &str, label: &str) -> String {
    let start = prompt
        .find(label)
        .unwrap_or_else(|| panic!("the reviewer prompt carries `{label}`"))
        + label.len();
    prompt[start..]
        .split(['\\', '\n', ' '])
        .next()
        .expect("a value follows the label")
        .to_string()
}

/// The prompt names the criterion revision and the subject digest, each with its own value.
///
/// The workspace digest the verdict is recorded under is a different fact from the subject the
/// reviewer read, and the two must not be confused: this test makes the goal's tree digest
/// differ from the request's snapshot digest and asserts that each label carries its own value.
#[tokio::test(flavor = "multi_thread")]
async fn the_reviewer_prompt_labels_the_criterion_revision_and_the_subject_digest() {
    let mut reviewer = ReviewerEndpoint::answering("DONE");
    let (fixture, id) = ordinary_turn_goal_with_criteria(
        "prompt-labels",
        json!([artifact_criterion("file", "report.txt")]),
        Some(reviewer.url()),
    );
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The report is ready."),
        ]),
    );
    tokio::time::timeout(
        std::time::Duration::from_secs(60),
        fixture.harness.run_once(
            fixture.identity.clone().with_turn("turn:labels"),
            "submission:labels",
            &json!({"text": "finish the goal"}),
            ordinary_turn_control(),
        ),
    )
    .await
    .expect("the ordinary turn returns")
    .expect("the turn runs");

    let request = reviewer.next_request(std::time::Duration::from_secs(30));
    // The whole request is scanned: the instruction is one JSON string inside the body, and the
    // labels are short enough not to be split by the encoding.
    let prompt = String::from_utf8_lossy(&request).into_owned();
    let instructions = prompt
        .split_once("Material:")
        .map(|(instructions, _)| instructions)
        .expect("the reviewer prompt has an instruction/material boundary");

    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings("turn:labels")
        .expect("bindings");
    assert_eq!(bindings.len(), 1);
    let binding = &bindings[0];
    assert_eq!(binding.state, "settled", "the review landed");
    let record: Value = {
        let evidence_ref = binding
            .evidence_ref
            .as_deref()
            .expect("the verdict evidence is durable");
        let stored: Value = serde_json::from_slice(
            &fixture
                .harness
                .store()
                .get_blob(evidence_ref)
                .expect("the evidence is readable"),
        )
        .expect("the evidence is JSON");
        // A spawned reviewer settles under a small reference document that names the record it
        // points at; a review settled without a child (unavailable, cancelled) settles under
        // the record itself.
        match stored["evaluatorEvidenceRef"].as_str() {
            Some(inner) if stored.get("subjectDigest").is_none() => serde_json::from_slice(
                &fixture
                    .harness
                    .store()
                    .get_blob(inner)
                    .expect("the evaluator record is readable"),
            )
            .expect("the evaluator record is JSON"),
            _ => stored,
        }
    };
    let subject_digest = record["subjectDigest"]
        .as_str()
        .expect("the record names its subject")
        .to_string();
    let card = goal_status(&fixture, &id);
    let revision = card["revision"].as_u64().expect("the goal has a revision");

    assert_ne!(
        binding.workspace_digest, subject_digest,
        "the tree the verdict lands under and the bytes the reviewer read are different facts"
    );
    assert_eq!(
        labeled_value(instructions, "Criterion revision: "),
        revision.to_string(),
        "the label carries the criterion revision the review was asked for: {prompt}"
    );
    assert_eq!(
        labeled_value(instructions, "Subject digest: "),
        subject_digest,
        "the label carries the snapshot digest the reviewer read: {prompt}"
    );
    assert!(
        !prompt.contains(&format!("Criterion revision: {}", binding.workspace_digest)),
        "the workspace digest is not passed off as the criterion revision: {prompt}"
    );
    assert_eq!(
        instructions.matches("Subject digest: ").count(),
        1,
        "the instructions carry exactly one subject digest label: {instructions}"
    );
    assert!(
        !instructions.contains("Workspace digest:"),
        "workspace digest is not a reviewer instruction label: {instructions}"
    );
    assert!(
        !instructions.contains(&format!("Subject digest: {}", binding.workspace_digest)),
        "the subject digest is the snapshot, not the tree the verdict lands under: {instructions}"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

// ---------------------------------------------------------------------------
// 16. Startup recovery retires a pending binding whatever its child row says (P1-4)
// ---------------------------------------------------------------------------

/// A settlement whose tuple is exactly the row on record, so the store's comparison is about
/// the verdict rather than about the fixture accidentally disagreeing with itself.
fn settlement_for(
    row: &pet_store::tasks::EvaluatorBindingRow,
    verdict: &str,
    evidence_ref: &str,
) -> pet_store::tasks::EvaluatorSettlement {
    pet_store::tasks::EvaluatorSettlement {
        task_id: row.task_id.clone(),
        parent_turn_id: row.parent_turn_id.clone(),
        goal_id: row.goal_id.clone(),
        goal_revision: row.goal_revision,
        criterion_revision: row.criterion_revision,
        workspace_digest: row.workspace_digest.clone(),
        artifact_refs: row.artifact_refs.clone(),
        verdict: verdict.to_string(),
        evidence_ref: evidence_ref.to_string(),
    }
}

/// The no-child shape on its own: a pending binding whose writer is gone is retired.
///
/// This is the regression the deleted test carried. Before the store wrapped "insert pending,
/// then settle unknown" in one transaction, a crash — or a failed second step — between the two
/// left a pending binding with no child row at all. The restart pass only knew child rows, so
/// nothing ever named this binding, it stayed `pending` forever, and a late `DONE` carrying the
/// same tuple was still accepted.
#[tokio::test]
async fn a_pending_evaluator_binding_without_a_child_is_retired_on_restart() {
    let root = temp_root("retire-pending-only");
    let workspace = root.join("workspace");
    let config = recovery_config(&root, &workspace);
    let harness = Harness::open(config.clone()).expect("the harness opens");
    {
        let store = harness.store();
        store
            .task_record_evaluator_binding(evaluator_binding(
                "evaluator:pending-only",
                "turn:pending-only",
                "goal:pending-only",
            ))
            .expect("the pending binding is recorded");
        // Positive control: a review that really was answered keeps its answer.
        store
            .task_record_evaluator_binding(evaluator_binding(
                "evaluator:answered",
                "turn:answered",
                "goal:answered",
            ))
            .expect("the answered binding is recorded");
        let answered = store
            .task_evaluator_bindings("turn:answered")
            .expect("bindings")
            .pop()
            .expect("the answered row");
        store
            .task_settle_evaluator(settlement_for(&answered, "done", "blob:done"))
            .expect("the verdict is written");
    }
    drop(harness);

    let reopened = Harness::open(config).expect("the restarted harness opens");
    let rows = reopened
        .store()
        .task_evaluator_bindings("turn:pending-only")
        .expect("bindings");
    assert_eq!(rows.len(), 1);
    assert_eq!(
        rows[0].state, "unknown",
        "a binding whose writer is gone is retired, not left pending"
    );
    assert_eq!(rows[0].verdict.as_deref(), Some("unknown"));
    assert!(
        reopened
            .store()
            .task_children("turn:pending-only")
            .expect("children")
            .is_empty(),
        "this is the no-child shape: nothing was ever spawned for it"
    );
    let late = reopened
        .store()
        .task_settle_evaluator(settlement_for(&rows[0], "done", "blob:late"))
        .expect("the settle attempt is answered");
    assert!(
        matches!(late, pet_store::tasks::EvaluatorSettleOutcome::Mismatch),
        "a retired binding refuses a late verdict, got {late:?}"
    );
    let answered = reopened
        .store()
        .task_evaluator_bindings("turn:answered")
        .expect("bindings");
    assert_eq!(answered.len(), 1);
    assert_eq!(
        answered[0].verdict.as_deref(),
        Some("done"),
        "an answered review survives the restart untouched"
    );
    assert_eq!(answered[0].evidence_ref.as_deref(), Some("blob:done"));
}

/// Every shape a crashed review can leave behind: no child row, a settled child, an unknown
/// child. All three become `unknown` on the next exclusive open, a late `DONE` is refused, and
/// a second open changes nothing.
///
/// An orphan list built from child rows can name none of these: `unsettled_runs` only reads
/// `spawned`/`queued`/`running`, so a child that settled before its binding was written — or one
/// a previous open already retired — is invisible to it. Recovery therefore enumerates the
/// pending bindings themselves. The lease is what makes that safe, and
/// `a_live_review_is_not_retired_by_a_second_writer_the_lease_refuses` is the contrast.
#[tokio::test]
async fn a_pending_binding_is_retired_on_restart_whatever_its_child_row_says() {
    for (label, child_state) in [
        ("no-child", None),
        ("settled-child", Some("settled")),
        ("unknown-child", Some("unknown")),
    ] {
        let root = temp_root(&format!("retire-shape-{label}"));
        let workspace = root.join("workspace");
        let config = recovery_config(&root, &workspace);
        let harness = Harness::open(config.clone()).expect("the harness opens");
        let session = harness.instance_identity().session_id.clone();
        {
            let store = harness.store();
            if let Some(state) = child_state {
                let mut row = child_row("evaluator:orphan", "turn:orphan", &session);
                row.state = state.to_string();
                store
                    .task_record_spawn(row)
                    .expect("the child row is durable");
            }
            store
                .task_record_evaluator_binding(evaluator_binding(
                    "evaluator:orphan",
                    "turn:orphan",
                    "goal:orphan",
                ))
                .expect("the pending binding is recorded");
            store
                .task_record_evaluator_binding(evaluator_binding(
                    "evaluator:answered",
                    "turn:answered",
                    "goal:answered",
                ))
                .expect("the answered binding is recorded");
            let answered = store
                .task_evaluator_bindings("turn:answered")
                .expect("bindings")
                .pop()
                .expect("the answered row");
            store
                .task_settle_evaluator(settlement_for(&answered, "done", "blob:done"))
                .expect("the verdict is written");
        }
        drop(harness);

        let reopened = Harness::open(config.clone()).expect("the restarted harness opens");
        let rows = reopened
            .store()
            .task_evaluator_bindings("turn:orphan")
            .expect("bindings");
        assert_eq!(rows.len(), 1, "{label}");
        assert_eq!(
            rows[0].state, "unknown",
            "{label}: a pending binding whose writer is gone is retired"
        );
        assert_eq!(
            rows[0].verdict.as_deref(),
            Some("unknown"),
            "{label}: the restart never invents a pass"
        );
        let answered = reopened
            .store()
            .task_evaluator_bindings("turn:answered")
            .expect("bindings");
        assert_eq!(answered.len(), 1, "{label}");
        assert_eq!(
            answered[0].verdict.as_deref(),
            Some("done"),
            "{label}: an answered review keeps its verdict"
        );
        assert_eq!(
            answered[0].evidence_ref.as_deref(),
            Some("blob:done"),
            "{label}: and its evidence"
        );

        let late = reopened
            .store()
            .task_settle_evaluator(settlement_for(&rows[0], "done", "blob:late"))
            .expect("the settle attempt is answered");
        assert!(
            matches!(late, pet_store::tasks::EvaluatorSettleOutcome::Mismatch),
            "{label}: a late DONE cannot revive a retired binding, got {late:?}"
        );
        drop(reopened);

        // A second open finds nothing left to do: retirement is idempotent.
        let third = Harness::open(config).expect("the second restarted harness opens");
        let again = third
            .store()
            .task_evaluator_bindings("turn:orphan")
            .expect("bindings");
        assert_eq!(again.len(), 1, "{label}");
        assert_eq!(
            again[0].state, "unknown",
            "{label}: a second open changes nothing"
        );
        assert_eq!(again[0].verdict.as_deref(), Some("unknown"), "{label}");
    }
}

/// A refusal with no child is one durable fact, never a pending row waiting to be retired.
///
/// The transaction is what removes the intermediate state the old two-step write could expose;
/// this test holds the observable half of that contract: after the call the row is `settled`,
/// no child row exists, and repeating the same refusal is a duplicate rather than a new write.
#[tokio::test]
async fn a_no_child_unknown_settle_writes_one_durable_fact() {
    use pet_store::tasks::EvaluatorSettleOutcome;

    let fixture = Fixture::new("settle-unknown-atomic", Script::new(vec![]));
    let binding = evaluator_binding("evaluator:refused", "turn:refused", "goal:refused");
    let store = fixture.harness.store();
    let outcome = store
        .task_settle_unknown_evaluator(binding.clone(), "blob:refused".into())
        .expect("the refusal is written");
    assert!(
        matches!(outcome, EvaluatorSettleOutcome::Written),
        "the refusal settles, got {outcome:?}"
    );
    let rows = store
        .task_evaluator_bindings("turn:refused")
        .expect("bindings");
    assert_eq!(rows.len(), 1);
    assert_eq!(
        rows[0].state, "settled",
        "one row, settled: no pending state is left for a restart to clean up"
    );
    assert_eq!(rows[0].verdict.as_deref(), Some("unknown"));
    assert_eq!(rows[0].evidence_ref.as_deref(), Some("blob:refused"));
    assert!(
        store
            .task_children("turn:refused")
            .expect("children")
            .is_empty(),
        "no child was ever spawned for a refused review"
    );

    let again = store
        .task_settle_unknown_evaluator(binding, "blob:refused".into())
        .expect("the repeat is answered");
    assert!(
        matches!(again, EvaluatorSettleOutcome::Duplicate),
        "the same refusal twice is a duplicate, not a second row, got {again:?}"
    );
    let rows = store
        .task_evaluator_bindings("turn:refused")
        .expect("bindings");
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].state, "settled");
}

// ---------------------------------------------------------------------------
// 14. The review's stop entry outlives the reviewer, and two reviews coexist
// ---------------------------------------------------------------------------

/// A check that holds until released, with its own flag files so two goals in one turn can be
/// told apart.
fn barrier_check_criterion_at(id: &str, stem: &str) -> Value {
    let command = if cfg!(windows) {
        json!([
            "C:/Windows/System32/cmd.exe",
            "/D",
            "/C",
            format!(
                r"echo x>target\{stem}-started.flag & for /l %i in (1,1,300) do if not exist target\{stem}-release.flag ping -n 2 127.0.0.1 >NUL"
            )
        ])
    } else {
        json!([
            "/bin/sh",
            "-c",
            format!(
                "echo x > target/{stem}-started.flag; while [ ! -f target/{stem}-release.flag ]; do sleep 0.1; done"
            )
        ])
    };
    json!({
        "id": id,
        "statement": "the slow condition holds",
        "required": true,
        "kind": "check",
        "independence": "machine",
        "evidence": {
            "command": command,
            "cwd": ".",
            "timeoutMs": 60000,
            "maxOutputBytes": 4096,
            "expectedExit": 0
        }
    })
}

/// A **model-created** goal in this workspace, judged by the evaluator, with the caller's
/// criteria.
///
/// `goal.update` refuses a host-created goal outside a continuation (`model_tools`), so an
/// ordinary turn could not submit one; using the host's goal here would make the submission
/// fail before the review path under test was ever reached. The record itself is the same one
/// `ordinary_turn_evaluator_goal` writes: model-created, evaluator judge, this workspace.
fn save_model_goal(fixture: &Fixture, goal_id: &str, criteria: Value) {
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({
        "mode": "all",
        "judge": "evaluator",
        "criteria": criteria,
    }))
    .expect("acceptance");
    let mut record = goal_record(acceptance);
    record.goal_id = goal_id.to_string();
    record.workspace_id = "workspace:evaluator-e2e".into();
    record.created_by = Some(pet_harness::goals::fold::GoalCreator::Model);
    fixture
        .harness
        .goal_service()
        .save(record, None, &format!("create:{goal_id}"))
        .expect("the goal is saved");
}

fn model_created_evaluator_goal(
    label: &str,
    goal_id: &str,
    criteria: Value,
    reviewer_endpoint: Option<&str>,
) -> (Fixture, String) {
    let fixture = Fixture::new(label, Script::new(vec![]));
    if let Some(endpoint) = reviewer_endpoint {
        configure_reviewer(&fixture, endpoint);
    }
    save_model_goal(&fixture, goal_id, criteria);
    (fixture, goal_id.to_string())
}

/// The evidence row of one check criterion, by its id.
fn check_evidence(card: &Value, id: &str) -> Value {
    card["evidence"]
        .as_array()
        .and_then(|rows| rows.iter().find(|row| row["criterionId"] == id))
        .cloned()
        .unwrap_or_else(|| panic!("no evidence for {id}: {card}"))
}

/// A stop through the product's own `cancel` port reaches the review's **slow check**, not only
/// the reviewer's model call.
///
/// The reviewer answers DONE, then the goal's required check blocks on a real barrier. The claim
/// is already sealed at that point, so the registry entry is the only handle a stop has: the
/// registration has to live past `independent`'s return, into `judge_observation`. Red before the
/// fix: the registration was a local of `independent`, so this `Backend::cancel` returned
/// `NotAttached` while the check was still running and the goal went on to complete.
#[tokio::test(flavor = "multi_thread")]
async fn a_stop_through_the_backend_reaches_an_ordinary_turn_s_slow_check() {
    const TURN: &str = "turn:slow-check-rpc";
    let mut reviewer = ReviewerEndpoint::answering("DONE");
    let (fixture, id) = model_created_evaluator_goal(
        "slow-check-rpc",
        "goal:slow-check-rpc",
        json!([
            artifact_criterion("file", "report.txt"),
            barrier_check_criterion(),
            manual_criterion("sign-off"),
        ]),
        Some(reviewer.url()),
    );
    std::fs::create_dir_all(fixture.workspace.join("target")).expect("barrier directory");
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The report is ready."),
        ]),
    );
    let harness = fixture.harness.clone();
    let identity = fixture.identity.clone().with_turn(TURN);
    let control = fixture.control();
    let turn = tokio::spawn(async move {
        harness
            .run_once(
                identity,
                "submission:slow-check-rpc",
                &json!({"text": "finish the goal"}),
                control,
            )
            .await
    });
    reviewer.next_request(std::time::Duration::from_secs(60));
    let started = fixture.workspace.join("target").join("started.flag");
    wait_for_file(&started, std::time::Duration::from_secs(60));

    let stop = pet_rpc::Backend::cancel(
        fixture.harness.as_ref(),
        &fixture.identity,
        Some(TURN),
        "user_stop",
    )
    .expect("the stop reaches the review while its check is still running");
    assert_eq!(stop.turn_id, TURN);

    std::fs::write(
        fixture.workspace.join("target").join("release.flag"),
        b"released",
    )
    .expect("the barrier is released");
    let report = tokio::time::timeout(std::time::Duration::from_secs(60), turn)
        .await
        .expect("the ordinary turn returns instead of finishing the check")
        .expect("the turn task did not panic")
        .expect("the turn returns its report");
    assert_eq!(report.turn_id, TURN);

    let card = wait_for_goal_status(&fixture, &id, "cancelled").await;
    assert_ne!(
        card["status"], "completed",
        "a stopped check cannot complete the goal: {card}"
    );
    assert!(
        card.get("lastReview")
            .is_none_or(|review| review.is_null() || review["verdict"] != "pass"),
        "the stopped turn's PASS is not reusable: {card}"
    );
    // The reviewer answered DONE before the check ran, so the binding legitimately records
    // that verdict; what the stop decides is the **goal**, and a verdict is not a completion.
    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(TURN)
        .expect("bindings");
    assert_eq!(bindings.len(), 1);
    assert_eq!(
        bindings[0].state, "settled",
        "the verdict is on record, not left pending for a late answer"
    );
    assert!(
        card.get("lastReview").is_none_or(|review| review.is_null()),
        "a stopped turn's PASS is cleared from the goal: {card}"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

/// The same stop through the backend reaches a **window delivery's** slow check.
///
/// A window is the scheduler's own entry, and its review runs exactly like an ordinary turn's:
/// after the terminal, with the claim sealed. The stop has to find the registration there too.
#[tokio::test(flavor = "multi_thread")]
async fn a_stop_through_the_backend_reaches_a_window_delivery_s_slow_check() {
    let mut reviewer = ReviewerEndpoint::answering("DONE");
    let (fixture, id) = evaluator_goal_with_criteria(
        "window-slow-check",
        json!([
            artifact_criterion("file", "report.txt"),
            barrier_check_criterion(),
            manual_criterion("sign-off"),
        ]),
        Some(reviewer.url()),
    );
    std::fs::create_dir_all(fixture.workspace.join("target")).expect("barrier directory");
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![write, ScriptedTurn::text("The report is ready.")]),
    );
    let identity = fixture.harness.instance_identity();
    let port = pet_harness::goals::HarnessGoalPort::new(
        fixture.harness.store().clone(),
        "workspace:evaluator-e2e",
        "config:workspace:evaluator-e2e",
    )
    .with_harness(fixture.harness.as_ref().clone());
    let accepted = pet_rpc::GoalPort::submit_window(
        &port,
        &json!({
            "goalId": id.clone(),
            "windowKey": "2026-12-14T02-00",
            "identity": identity.to_value(),
        }),
    )
    .await
    .expect("the window delivery is answered");
    assert_eq!(accepted["delivery"], "accepted", "{accepted}");
    // The delivered window records the turn it bought before the receipt is sent; `lastTurnId`
    // is only written when the turn finishes, which is after the review this test stops.
    let delivered = goal_status(&fixture, &id);
    let turn_id = delivered["continuationAttempts"]
        .as_array()
        .and_then(|attempts| attempts.last())
        .and_then(|attempt| attempt["turnId"].as_str())
        .expect("the delivered window recorded its turn")
        .to_string();

    reviewer.next_request(std::time::Duration::from_secs(60));
    let started = fixture.workspace.join("target").join("started.flag");
    wait_for_file(&started, std::time::Duration::from_secs(60));

    let stop = pet_rpc::Backend::cancel(
        fixture.harness.as_ref(),
        &identity,
        Some(turn_id.as_str()),
        "user_stop",
    )
    .expect("the stop reaches the window's review while its check is still running");
    assert_eq!(stop.turn_id, turn_id);

    std::fs::write(
        fixture.workspace.join("target").join("release.flag"),
        b"released",
    )
    .expect("the barrier is released");
    let card = wait_for_goal_status(&fixture, &id, "cancelled").await;
    assert_ne!(
        card["status"], "completed",
        "a stopped window check cannot complete the goal: {card}"
    );
    assert!(
        card.get("lastReview").is_none_or(|review| review.is_null()),
        "a stopped window's PASS is cleared from the goal: {card}"
    );
    // The reviewer answered DONE before the check ran, so the binding legitimately records that
    // verdict; what the stop decides is the **goal**, and a verdict is not a completion.
    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(&turn_id)
        .expect("bindings");
    assert_eq!(bindings.len(), 1);
    assert_eq!(
        bindings[0].state, "settled",
        "the verdict is on record, not left pending for a late answer"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

/// A stop that lands while the reviewer is still waiting starts **no** check command.
///
/// The reviewer never answers; the stop arrives at its barrier. `judge_observation` sees the
/// stopped token before every check, so the barrier command never runs and its row says so —
/// "not started" is a fact about this turn, not an inference from a missing file.
#[tokio::test(flavor = "multi_thread")]
async fn a_stop_before_the_reviewer_answers_never_starts_the_check() {
    const TURN: &str = "turn:stop-before-check";
    let mut reviewer = ReviewerEndpoint::holding();
    let (fixture, id) = model_created_evaluator_goal(
        "stop-before-check",
        "goal:stop-before-check",
        json!([
            artifact_criterion("file", "report.txt"),
            barrier_check_criterion(),
            manual_criterion("sign-off"),
        ]),
        Some(reviewer.url()),
    );
    std::fs::create_dir_all(fixture.workspace.join("target")).expect("barrier directory");
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The report is ready."),
        ]),
    );
    let harness = fixture.harness.clone();
    let identity = fixture.identity.clone().with_turn(TURN);
    let control = fixture.control();
    let turn = tokio::spawn(async move {
        harness
            .run_once(
                identity,
                "submission:stop-before-check",
                &json!({"text": "finish the goal"}),
                control,
            )
            .await
    });
    reviewer.next_request(std::time::Duration::from_secs(60));
    pet_rpc::Backend::cancel(
        fixture.harness.as_ref(),
        &fixture.identity,
        Some(TURN),
        "user_stop",
    )
    .expect("the stop names the turn whose reviewer is waiting");
    tokio::time::timeout(std::time::Duration::from_secs(60), turn)
        .await
        .expect("the ordinary turn returns instead of waiting out the reviewer")
        .expect("the turn task did not panic")
        .expect("the turn returns its report");

    let card = goal_status(&fixture, &id);
    assert_ne!(
        card["status"], "completed",
        "a stopped review cannot complete the goal: {card}"
    );
    let gate = check_evidence(&card, "gate");
    assert_eq!(
        gate["passed"], false,
        "a check that never ran did not pass: {gate}"
    );
    // The evidence row carries only `passed`; "it never ran" is proven by the command's own
    // barrier file never appearing, which no other path in this test writes.
    assert!(
        !fixture
            .workspace
            .join("target")
            .join("started.flag")
            .exists(),
        "no command may start after the stop"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

/// After a stop during the first goal's review, the second goal's check never starts either.
///
/// Two goals are submitted in one ordinary turn. The stop lands while goal A's reviewer is
/// waiting; the turn then reaches goal B with a cancelled token. B must close as `unknown`
/// without running its check command — "the turn is stopped" is a fact about the turn, not about
/// the goal whose reviewer happened to be first.
#[tokio::test(flavor = "multi_thread")]
async fn a_stop_during_the_first_review_never_starts_the_second_goal_s_check() {
    const TURN: &str = "turn:two-goals-one-stop";
    let mut reviewer = ReviewerEndpoint::holding();
    let fixture = Fixture::new("two-goals-one-stop", Script::new(vec![]));
    configure_reviewer(&fixture, reviewer.url());
    let mut ids = Vec::new();
    for (goal_id, stem) in [("goal:first-check", "a"), ("goal:second-check", "b")] {
        save_model_goal(
            &fixture,
            goal_id,
            json!([
                artifact_criterion("file", "report.txt"),
                barrier_check_criterion_at("gate", stem),
                manual_criterion("sign-off"),
            ]),
        );
        ids.push(goal_id.to_string());
    }
    std::fs::create_dir_all(fixture.workspace.join("target")).expect("barrier directory");
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "goal.update".into(),
                    arguments: json!({"goalId": ids[0], "status": "submit_review", "evidence": "audit only"}),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "goal.update".into(),
                    arguments: json!({"goalId": ids[1], "status": "submit_review", "evidence": "audit only"}),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::text("Both reports are ready."),
        ]),
    );
    let harness = fixture.harness.clone();
    let identity = fixture.identity.clone().with_turn(TURN);
    let control = fixture.control();
    let turn = tokio::spawn(async move {
        harness
            .run_once(
                identity,
                "submission:two-goals-one-stop",
                &json!({"text": "finish both goals"}),
                control,
            )
            .await
    });
    reviewer.next_request(std::time::Duration::from_secs(60));
    pet_rpc::Backend::cancel(
        fixture.harness.as_ref(),
        &fixture.identity,
        Some(TURN),
        "user_stop",
    )
    .expect("the stop names the turn that owns both reviews");
    tokio::time::timeout(std::time::Duration::from_secs(60), turn)
        .await
        .expect("the ordinary turn returns")
        .expect("the turn task did not panic")
        .expect("the turn returns its report");

    for (goal_id, stem) in [(&ids[0], "a"), (&ids[1], "b")] {
        let card = goal_status(&fixture, goal_id);
        assert_ne!(
            card["status"], "completed",
            "a stopped turn completes nothing ({stem}): {card}"
        );
        let gate = check_evidence(&card, "gate");
        assert_eq!(
            gate["passed"], false,
            "{stem}: a check that never ran did not pass: {gate}"
        );
        assert!(
            !fixture
                .workspace
                .join("target")
                .join(format!("{stem}-started.flag"))
                .exists(),
            "{stem}: no command may start after the stop"
        );
    }
    reviewer.close(std::time::Duration::from_secs(30));
}

/// A check whose `cwd` names a directory that does not exist.
///
/// The verifier resolves the working directory before it runs anything, so judging a goal with
/// this criterion is an **error** — not a check that ran and failed. That is the shape the
/// orchestration has to survive: one goal's review cannot even be judged while the next goal's
/// review is still owed.
fn absent_check_criterion(id: &str) -> Value {
    let command = if cfg!(windows) {
        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit 0"])
    } else {
        json!(["/bin/sh", "-c", "exit 0"])
    };
    json!({
        "id": id,
        "statement": "the gate holds",
        "required": true,
        "kind": "check",
        "independence": "machine",
        "evidence": {
            "command": command,
            "cwd": "absent-check-directory",
            "timeoutMs": 60000,
            "maxOutputBytes": 4096,
            "expectedExit": 0
        }
    })
}

/// A check that passes and counts its own runs: one appended line per execution.
///
/// The file lives under `target/`, which the workspace walk excludes, so proving the command ran
/// cannot itself invalidate the evidence that proves it.
fn counting_check_criterion(id: &str, stem: &str) -> Value {
    let command = if cfg!(windows) {
        json!([
            "C:/Windows/System32/cmd.exe",
            "/D",
            "/C",
            format!(r"echo x>>target\{stem}-runs.txt")
        ])
    } else {
        json!(["/bin/sh", "-c", format!("echo x >> target/{stem}-runs.txt")])
    };
    json!({
        "id": id,
        "statement": "the gate holds",
        "required": true,
        "kind": "check",
        "independence": "machine",
        "evidence": {
            "command": command,
            "cwd": ".",
            "timeoutMs": 60000,
            "maxOutputBytes": 4096,
            "expectedExit": 0
        }
    })
}

/// One goal's review failing must not cancel, skip, or half-settle the other goal's review.
///
/// Both goals are submitted in one ordinary turn and both reviewers answer `DONE`. Goal A's
/// required check cannot be judged at all — its `cwd` does not exist, so `judge_observation`
/// returns an error instead of a verdict — while B's check runs and passes. The turn's review
/// sweep must carry A's failure as its reported error and still judge B: B completes exactly
/// once, and A's own binding settles at the revision and reviewer child it was captured with,
/// leaving nothing pending behind.
///
/// A's binding records the reviewer's own `DONE`, because that answer really happened and is the
/// binding's fact; what failed is the judgment landed on it, so A's goal keeps no pass and no
/// new revision. The failure reaches the caller only through the fold's log line
/// (`goal fold <turn>: <reason>` in `turn_lifecycle`); the turn itself still returns its report,
/// which is why B's review is reached at all.
#[tokio::test(flavor = "multi_thread")]
async fn a_failing_review_leaves_the_other_goal_s_review_and_completion_intact() {
    const TURN: &str = "turn:two-goals-one-failing-review";
    const A: &str = "goal:a-review-fails";
    const B: &str = "goal:b-goal-survives";
    let mut reviewer = ReviewerEndpoint::controlled();
    let fixture = Fixture::new("two-goals-one-failing-review", Script::new(vec![]));
    configure_reviewer(&fixture, reviewer.url());
    save_model_goal(
        &fixture,
        A,
        json!([
            artifact_criterion("file", "report.txt"),
            absent_check_criterion("gate"),
        ]),
    );
    save_model_goal(
        &fixture,
        B,
        json!([
            artifact_criterion("file", "report.txt"),
            counting_check_criterion("gate", "b"),
        ]),
    );
    let (revision_a, _) = fixture
        .harness
        .goal_service()
        .read(A)
        .expect("A reads")
        .expect("A exists");
    std::fs::create_dir_all(fixture.workspace.join("target")).expect("target directory");
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "goal.update".into(),
                    arguments: json!({"goalId": A, "status": "submit_review", "evidence": "audit only"}),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "goal.update".into(),
                    arguments: json!({"goalId": B, "status": "submit_review", "evidence": "audit only"}),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::text("Both reports are ready."),
        ]),
    );
    let harness = fixture.harness.clone();
    let identity = fixture.identity.clone().with_turn(TURN);
    let control = fixture.control();
    let turn = tokio::spawn(async move {
        harness
            .run_once(
                identity,
                "submission:two-goals-one-failing-review",
                &json!({"text": "finish both goals"}),
                control,
            )
            .await
    });
    // The sweep reviews one goal at a time, in goal-id order: A's request is answered, its
    // judgment fails, and only then is B's review asked for.
    let (first, answer_a) = reviewer.next_verdict(std::time::Duration::from_secs(60));
    assert_eq!(first, 0, "the first review belongs to goal A");
    answer_a
        .send("DONE".into())
        .expect("A's reviewer is still connected");
    let (second, answer_b) = reviewer.next_verdict(std::time::Duration::from_secs(60));
    assert_eq!(
        second, 1,
        "B's review is still asked for after A's judgment failed"
    );
    answer_b
        .send("DONE".into())
        .expect("B's reviewer is still connected");
    tokio::time::timeout(std::time::Duration::from_secs(60), turn)
        .await
        .expect("the ordinary turn returns")
        .expect("the turn task did not panic")
        .expect("the turn returns its report");

    let rows = fixture
        .harness
        .store()
        .task_evaluator_bindings(TURN)
        .expect("bindings");
    let children = fixture
        .harness
        .store()
        .task_children(TURN)
        .expect("children");

    // B's review ran to completion, once, and completed its goal.
    let card_b = wait_for_goal_status(&fixture, B, "completed").await;
    assert_eq!(
        card_b["lastReview"]["verdict"].as_str(),
        Some("pass"),
        "B's own DONE is its verdict: {card_b}"
    );
    assert_eq!(
        check_evidence(&card_b, "gate")["passed"],
        true,
        "B's check really ran and passed: {card_b}"
    );
    let runs = std::fs::read_to_string(fixture.workspace.join("target").join("b-runs.txt"))
        .expect("B's check recorded its one run");
    assert_eq!(
        runs.lines().count(),
        1,
        "B's check ran exactly once: {runs:?}"
    );
    assert_eq!(
        reviewer.served(),
        2,
        "one reviewer call per goal: A's failure bought no retry, and B was reviewed once"
    );

    // A was judged and the judgment failed: the goal is untouched by it, not completed.
    let card_a = goal_status(&fixture, A);
    assert_eq!(
        card_a["status"], "active",
        "a review whose check cannot be judged completes nothing: {card_a}"
    );
    assert_eq!(
        card_a["revision"], revision_a,
        "the failed judgment never advanced A's revision: {card_a}"
    );
    assert!(
        card_a
            .get("lastReview")
            .is_none_or(|review| review.is_null() || review["verdict"] != "pass"),
        "A keeps no reusable pass: {card_a}"
    );
    // The error is carried to the fold, not folded into the goal: A has no observation of this
    // turn at all. A judgment that "landed" a failed check would leave evidence rows and a
    // last-turn id behind, which is the swallowed-error shape this test exists to tell apart.
    assert!(
        card_a["lastTurnId"].is_null()
            && card_a["evidence"]
                .as_array()
                .is_some_and(|rows| rows.is_empty()),
        "A's failed judgment left no folded observation: {card_a}"
    );

    // Both bindings settled at the revision and reviewer child they were captured with; none is
    // left pending for a late answer.
    assert_eq!(rows.len(), 2, "one binding per reviewed goal: {rows:#?}");
    assert!(
        rows.iter().all(|row| row.state == "settled"),
        "no binding is left pending: {rows:#?}"
    );
    assert!(
        children.iter().all(|child| child.state != "running"),
        "no reviewer child outlives the turn: {children:#?}"
    );
    let row_a = rows
        .iter()
        .find(|row| row.goal_id == A)
        .expect("A's review has a binding");
    assert_eq!(
        (row_a.goal_revision, row_a.criterion_revision),
        (revision_a, revision_a),
        "A's review settles at the revision it was captured with: {row_a:#?}"
    );
    assert_eq!(
        row_a.verdict.as_deref(),
        Some("done"),
        "the reviewer's DONE is on record; the check is what failed: {row_a:#?}"
    );
    for (goal, label) in [(A, "A"), (B, "B")] {
        let row = rows
            .iter()
            .find(|row| row.goal_id == goal)
            .unwrap_or_else(|| panic!("{label}'s review has a binding: {rows:#?}"));
        let child = children
            .iter()
            .find(|child| child.task_id == row.task_id)
            .unwrap_or_else(|| panic!("{label}'s binding names no child of this turn: {row:#?}"));
        assert_eq!(
            child.role_id.as_deref(),
            Some("reviewer"),
            "{label}'s binding names the reviewer child that really ran: {child:#?}"
        );
    }
    reviewer.close(std::time::Duration::from_secs(30));
}

/// Two reviews overlap on one branch, and a stop naming the first reaches only the first.
///
/// Turn A's terminal is published (its claim released) while its reviewer is still waiting, so
/// turn B can run and register its own review. One registry slot per branch made B overwrite A:
/// a stop naming A then matched neither the registry nor A's sealed claim. With one entry per
/// turn, A is cancellable and B keeps waiting — and a late stop naming A afterwards must not
/// touch B, which still delivers its DONE.
#[tokio::test(flavor = "multi_thread")]
async fn overlapping_reviews_are_cancelled_one_at_a_time() {
    const TURN_A: &str = "turn:overlap-a";
    const TURN_B: &str = "turn:overlap-b";
    let mut reviewer = ReviewerEndpoint::controlled();
    let fixture = Fixture::new("overlap-reviews", Script::new(vec![]));
    configure_reviewer(&fixture, reviewer.url());
    let mut ids = Vec::new();
    for goal_id in ["goal:overlap-a", "goal:overlap-b"] {
        save_model_goal(
            &fixture,
            goal_id,
            json!([artifact_criterion("file", "report.txt")]),
        );
        ids.push(goal_id.to_string());
    }
    let write_a = write_report_turn(&fixture);
    // B's own turn writes the report before it submits: the artifact criterion is judged on a
    // write in the **reviewed turn**, so a submission whose turn wrote nothing can never pass.
    let write_b = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write_a,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": ids[0], "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The first report is ready."),
            write_b,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": ids[1], "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The second report is ready."),
        ]),
    );

    let harness = fixture.harness.clone();
    let identity_a = fixture.identity.clone().with_turn(TURN_A);
    let control_a = fixture.control();
    let turn_a = tokio::spawn(async move {
        harness
            .run_once(
                identity_a,
                "submission:overlap-a",
                &json!({"text": "finish the first goal"}),
                control_a,
            )
            .await
    });
    // A's reviewer is waiting; its turn has already published its terminal, so the branch is
    // free for B.
    let (first, answer_a) = reviewer.next_verdict(std::time::Duration::from_secs(60));
    assert_eq!(first, 0);

    let harness = fixture.harness.clone();
    let identity_b = fixture.identity.clone().with_turn(TURN_B);
    let control_b = fixture.control();
    let turn_b = tokio::spawn(async move {
        harness
            .run_once(
                identity_b,
                "submission:overlap-b",
                &json!({"text": "finish the second goal"}),
                control_b,
            )
            .await
    });
    let (second, answer_b) = reviewer.next_verdict(std::time::Duration::from_secs(60));
    assert_eq!(second, 1, "the second request belongs to the second turn");

    // The stop names A. It must reach A's registration although B registered after it.
    let stop = pet_rpc::Backend::cancel(
        fixture.harness.as_ref(),
        &fixture.identity,
        Some(TURN_A),
        "user_stop",
    )
    .expect("A's review is still a stop entry while B's review runs");
    assert_eq!(stop.turn_id, TURN_A);
    drop(answer_a);

    let report_a = tokio::time::timeout(std::time::Duration::from_secs(60), turn_a)
        .await
        .expect("A's turn returns")
        .expect("A's task did not panic")
        .expect("A's turn returns its report");
    assert_eq!(report_a.turn_id, TURN_A);
    let card_a = goal_status(&fixture, &ids[0]);
    assert_ne!(card_a["status"], "completed", "A was stopped: {card_a}");
    let bindings_a = fixture
        .harness
        .store()
        .task_evaluator_bindings(TURN_A)
        .expect("bindings");
    assert_eq!(bindings_a.len(), 1);
    assert_eq!(
        bindings_a[0].verdict.as_deref(),
        Some("unknown"),
        "A's review is unknown, never a late pass"
    );

    // A second, later stop naming A has nothing to stop and must not touch B.
    let late = pet_rpc::Backend::cancel(
        fixture.harness.as_ref(),
        &fixture.identity,
        Some(TURN_A),
        "user_stop",
    );
    match late {
        Ok(outcome) => panic!("A's review was already stopped, got {outcome:?}"),
        Err(fault) => assert_eq!(
            fault.code,
            pet_rpc::RpcCode::NotAttached,
            "a late stop names a review nobody holds: {fault:?}"
        ),
    }

    // B still answers its own DONE and completes.
    answer_b
        .send("DONE".into())
        .expect("B's reviewer is still connected");
    let report_b = tokio::time::timeout(std::time::Duration::from_secs(60), turn_b)
        .await
        .expect("B's turn returns")
        .expect("B's task did not panic")
        .expect("B's turn returns its report");
    assert_eq!(report_b.turn_id, TURN_B);
    let card_b = wait_for_goal_status(&fixture, &ids[1], "completed").await;
    assert_eq!(
        card_b["lastReview"]["verdict"].as_str(),
        Some("pass"),
        "B's DONE is its own verdict: {card_b}"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

// ---------------------------------------------------------------------------
// 16. One owner for an ordinary turn's end: sweep, pool, and the review's binding
// ---------------------------------------------------------------------------

/// Polls `check` until it answers true, and fails the test by name if it never does.
///
/// Every obligation these tests assert is completed on a spawned task — the sweep, the reviewer's
/// stop, the pool's reclamation. Waiting for the fact instead of sleeping and hoping is what
/// keeps a red result red.
fn wait_until(label: &str, limit: std::time::Duration, mut check: impl FnMut() -> bool) {
    let deadline = std::time::Instant::now() + limit;
    loop {
        if check() {
            return;
        }
        assert!(std::time::Instant::now() < deadline, "{label}");
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
}

/// How many times this turn's budget pool was reclaimed.
///
/// `end_turn` writes one `task_budget` row exactly when it drops the retained state; a second
/// end of the same turn has nothing left to write. Counting the rows is therefore counting
/// reclaimals, not a duration.
fn pool_reclamations(store: &Store, turn: &str) -> usize {
    store
        .audit_log(500)
        .expect("the audit log reads")
        .into_iter()
        .filter(|row| row.kind == "task_budget" && row.detail["turnId"] == turn)
        .count()
}

/// A plain (non-detached) child, held by the reviewer endpoint so only the turn's end can stop it.
fn plain_child_spawn(task: &str) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "task.spawn".into(),
        arguments: json!({
            "task": task,
            "roleId": "reviewer",
            "workspaceMode": "read_only",
            "budget": {"modelRequests": 2},
            "deadlineMs": 300_000,
        }),
        delay_ms: None,
    }
}

/// A detached child: the user's school authorized it, so a normal end must leave it alone.
fn detached_child_spawn(task: &str) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "task.spawn".into(),
        arguments: json!({
            "task": task,
            "roleId": "reviewer",
            "workspaceMode": "read_only",
            "budget": {"modelRequests": 2},
            "deadlineMs": 300_000,
            "detach": true,
        }),
        delay_ms: None,
    }
}

/// The review-panic hook is process-wide; the tests that arm it take this lock so two of them
/// cannot overwrite each other's stage.
static REVIEW_PANIC_HOOK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

/// The hook's guard.
///
/// The panic tests hold this for their whole body: the hook is process-wide, so serialising them
/// is what keeps one test's stage out of another's. A tokio mutex has no poisoning, so a test that
/// fails while holding it does not decide whether the next one may run.
async fn review_panic_hook() -> tokio::sync::MutexGuard<'static, ()> {
    REVIEW_PANIC_HOOK.lock().await
}

/// Arms the review-panic hook for exactly one turn and clears it on every exit, including a
/// panic — a leaked hook would panic the next test's review.
struct PanicAtReview;

impl PanicAtReview {
    fn new(turn: &str) -> PanicAtReview {
        std::env::set_var("PET_TEST_PANIC_STAGE", format!("review:{turn}"));
        PanicAtReview
    }
}

impl Drop for PanicAtReview {
    fn drop(&mut self) {
        std::env::remove_var("PET_TEST_PANIC_STAGE");
    }
}

/// A panic in the review that runs **after** the terminal still ends the turn it belongs to.
///
/// The review starts after `run_turn` returned, outside the entry point's `catch_unwind`. Red
/// before the fix: the panic skipped `end_turn`, so the sweep was scheduled but the parent pool
/// stayed behind for a child nobody would collect, and the reviewer's binding stayed pending — a
/// later answer could still become this review's verdict. The hook panics at the one point a test
/// can reach, after the reviewer was spawned and before its answer, so all three obligations
/// exist at once.
#[tokio::test(flavor = "multi_thread")]
async fn a_review_panic_still_ends_its_pool_children_and_binding() {
    const TURN: &str = "turn:review-panic";
    let _hook = review_panic_hook().await;
    let mut reviewer = ReviewerEndpoint::holding();
    let (fixture, id) = model_created_evaluator_goal(
        "review-panic",
        "goal:review-panic",
        json!([artifact_criterion("file", "report.txt")]),
        Some(reviewer.url()),
    );
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            // No sibling here: the review runs after the terminal and only over a quiescent
            // turn, so a child still running would keep the review from being asked at all.
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The report is ready."),
        ]),
    );

    let _stage = PanicAtReview::new(TURN);
    let harness = fixture.harness.clone();
    let identity = fixture.identity.clone().with_turn(TURN);
    let run = tokio::spawn(async move {
        harness
            .run_once(
                identity,
                "submission:review-panic",
                &json!({"text": "finish the goal"}),
                ordinary_turn_control(),
            )
            .await
    });
    let joined = tokio::time::timeout(std::time::Duration::from_secs(60), run)
        .await
        .expect("the panicked turn returns instead of hanging");
    let panic = joined.expect_err("the injected panic unwinds the turn");
    assert!(
        panic.is_panic(),
        "the turn failed with a real panic: {panic}"
    );

    // The pool, the binding and the children are all settled by the guard's unwind, on spawned
    // tasks: wait for the facts, not for a duration.
    wait_until(
        "the panicked turn's pool is reclaimed",
        std::time::Duration::from_secs(30),
        || fixture.harness.tasks().pool(TURN).is_none(),
    );
    let children = fixture
        .harness
        .store()
        .task_children(TURN)
        .expect("children");
    assert_eq!(
        children.len(),
        1,
        "the reviewer is the panicked turn's only child: {children:?}"
    );
    assert!(
        children
            .iter()
            .all(|row| row.state == "settled" || row.state == "unknown"),
        "no child outlives the panicked turn: {children:?}"
    );
    let results = fixture.harness.store().task_results(TURN).expect("results");
    assert!(
        results.len() <= 1,
        "the cancelled reviewer is recorded at most once: {results:?}"
    );

    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(TURN)
        .expect("bindings");
    assert_eq!(bindings.len(), 1, "one review, one binding");
    assert_eq!(
        bindings[0].state, "settled",
        "the abandoned review is retired, not left pending"
    );
    assert_eq!(
        bindings[0].verdict.as_deref(),
        Some("unknown"),
        "a review that never answered is unknown"
    );
    assert!(
        goal_status(&fixture, &id)["status"] != "completed",
        "a panicked review completed the goal: {}",
        goal_status(&fixture, &id)
    );
    assert_eq!(
        pool_reclamations(fixture.harness.store(), TURN),
        1,
        "the pool is reclaimed exactly once"
    );

    // The branch is usable afterwards: the panicked turn released its claim.
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![ScriptedTurn::text("the branch still runs")]),
    );
    let report = fixture
        .harness
        .run_once(
            fixture
                .identity
                .clone()
                .with_turn("turn:after-review-panic"),
            "submission:after-review-panic",
            &json!({"text": "continue"}),
            ordinary_turn_control(),
        )
        .await
        .expect("the same branch still accepts a turn");
    assert_eq!(report.turn_id, "turn:after-review-panic");
    reviewer.close(std::time::Duration::from_secs(30));
}

/// Aborting the public `run_goal` future at the reviewer barrier leaves nothing behind.
///
/// `run_goal` awaits its own body, so dropping the future is the caller's abort. Red before the
/// fix: the reviewer kept working with no waiter, its binding stayed pending (a late DONE could
/// still be accepted as this review's), and nothing settled it. The guard holds the real task id:
/// the drop stops the child and retires only its own pending row.
#[tokio::test(flavor = "multi_thread")]
async fn a_dropped_run_goal_closes_its_reviewer_binding_and_pool() {
    let mut reviewer = ReviewerEndpoint::holding();
    let (fixture, id) = evaluator_goal_with_criteria(
        "dropped-goal",
        json!([artifact_criterion("file", "report.txt")]),
        Some(reviewer.url()),
    );
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![write, ScriptedTurn::text("The report is ready.")]),
    );
    // The public `run_goal` future is the caller's handle. It has to be *polled* to reach the
    // reviewer, so it runs on its own task; `abort` then drops exactly that future.
    let harness = fixture.harness.clone();
    let goal_id = id.clone();
    let identity = fixture.identity.clone();
    let run = tokio::spawn(async move {
        harness
            .run_goal(&goal_id, identity, CancelToken::new())
            .await
    });
    // The reviewer's request is in flight: the attempt is waiting inside `wait_evaluator`.
    reviewer.next_request(std::time::Duration::from_secs(60));
    let held = fixture.harness.tasks().held_turns();
    assert_eq!(
        held.len(),
        1,
        "the attempt holds exactly its own pool: {held:?}"
    );
    let parent_turn = held[0].clone();
    run.abort();
    assert!(
        run.await.is_err_and(|error| error.is_cancelled()),
        "the attempt was aborted at the reviewer barrier"
    );

    wait_until(
        "the abandoned review is retired",
        std::time::Duration::from_secs(30),
        || {
            fixture
                .harness
                .store()
                .task_evaluator_bindings(&parent_turn)
                .is_ok_and(|rows| {
                    rows.len() == 1
                        && rows[0].state == "settled"
                        && rows[0].verdict.as_deref() == Some("unknown")
                })
        },
    );
    wait_until(
        "the dropped attempt's pool is reclaimed",
        std::time::Duration::from_secs(30),
        || fixture.harness.tasks().pool(&parent_turn).is_none(),
    );
    let children = fixture
        .harness
        .store()
        .task_children(&parent_turn)
        .expect("children");
    assert_eq!(
        children.len(),
        1,
        "the attempt started one reviewer: {children:?}"
    );
    assert!(
        children[0].state == "settled" || children[0].state == "unknown",
        "the reviewer does not outlive the dropped run: {children:?}"
    );
    assert!(
        goal_status(&fixture, &id)["status"] != "completed",
        "a dropped goal attempt completed the goal"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

/// Dropping the public `run_once` future detaches the turn; the turn still settles and cleans up.
///
/// The contract is stated on `Harness::run_once`: a dropped future is not a stop. This is the
/// evidence — the reviewer still answers, its verdict is consumed, its binding settles, and the
/// pool and the reviewer are gone when the work is done. A dropped-run test at the provider gate
/// proves only that the terminal still lands; this one proves the work *after* the terminal does.
#[tokio::test(flavor = "multi_thread")]
async fn a_dropped_run_once_still_settles_its_review_and_reclaims_its_pool() {
    const TURN: &str = "turn:dropped-review";
    let mut reviewer = ReviewerEndpoint::controlled();
    let (fixture, id) = model_created_evaluator_goal(
        "dropped-review",
        "goal:dropped-review",
        json!([artifact_criterion("file", "report.txt")]),
        Some(reviewer.url()),
    );
    let write = write_report_turn(&fixture);
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            write,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": id, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("The report is ready."),
        ]),
    );
    let payload = json!({"text": "finish the goal"});
    // Same contract as the `run_goal` case: the future must be polled to reach the reviewer, and
    // aborting its task drops exactly that future — which is the detach under test.
    let harness = fixture.harness.clone();
    let identity = fixture.identity.clone().with_turn(TURN);
    let run = tokio::spawn(async move {
        harness
            .run_once(
                identity,
                "submission:dropped-review",
                &payload,
                ordinary_turn_control(),
            )
            .await
    });
    let (index, answer) = reviewer.next_verdict(std::time::Duration::from_secs(60));
    assert_eq!(index, 0, "the review is the turn's only reviewer");
    run.abort();
    assert!(
        run.await.is_err_and(|error| error.is_cancelled()),
        "the caller's future was dropped at the reviewer barrier"
    );
    answer
        .send("DONE".into())
        .expect("the reviewer answers the dropped turn");

    wait_until(
        "the dropped turn settles the verdict it started",
        std::time::Duration::from_secs(60),
        || {
            fixture
                .harness
                .store()
                .task_evaluator_bindings(TURN)
                .is_ok_and(|rows| rows.len() == 1 && rows[0].state == "settled")
        },
    );
    let bindings = fixture
        .harness
        .store()
        .task_evaluator_bindings(TURN)
        .expect("bindings");
    assert_eq!(
        bindings[0].verdict.as_deref(),
        Some("done"),
        "the verdict on record is the reviewer's answer"
    );
    assert!(
        !bindings.iter().any(|binding| binding.state == "pending"),
        "no binding is left for a late answer"
    );
    wait_until(
        "the dropped turn's reviewer is stopped",
        std::time::Duration::from_secs(60),
        || {
            fixture
                .harness
                .store()
                .task_children(TURN)
                .is_ok_and(|rows| {
                    rows.iter()
                        .all(|row| row.state == "settled" || row.state == "unknown")
                })
        },
    );
    wait_until(
        "the dropped turn's pool is reclaimed",
        std::time::Duration::from_secs(60),
        || fixture.harness.tasks().pool(TURN).is_none(),
    );
    assert_eq!(
        goal_status(&fixture, &id)["status"],
        "completed",
        "the dropped future detached the turn, and the turn finished its own work"
    );
    assert_eq!(
        pool_reclamations(fixture.harness.store(), TURN),
        1,
        "the pool is reclaimed exactly once"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

/// A terminal that cannot be written still collects the plain child and keeps the detached one.
///
/// The failure is a real one: a trigger refuses every `turn_terminal` insert, so the turn's error
/// path runs. The sweep then cancels the child the turn did not authorize to outlive it, leaves
/// the detached one alone, and the pool is reclaimed once — here only after the detached child it
/// is still needed by is stopped.
#[tokio::test(flavor = "multi_thread")]
async fn a_terminal_that_cannot_be_written_still_collects_its_children() {
    const TURN: &str = "turn:terminal-fault-children";
    let mut reviewer = ReviewerEndpoint::holding();
    let fixture = Fixture::new("terminal-fault-children", Script::new(vec![]));
    configure_reviewer(&fixture, reviewer.url());
    let fixture = with_turn_script(
        fixture,
        Script::new(vec![
            ScriptedTurn::tool_use(vec![
                plain_child_spawn("a plain sibling the failed turn has to collect"),
                detached_child_spawn("a detached sibling the school authorized"),
            ]),
            ScriptedTurn::text("both children were started"),
        ]),
    );
    // The store lives exactly where `Fixture::new` put it: the first argument it handed
    // `HarnessConfig::new` is the data root, and `db_path` resolves the same base.
    let sql = rusqlite::Connection::open(pet_store::schema::db_path(&fixture.root))
        .expect("the store's database");
    sql.execute_batch(
        "CREATE TRIGGER terminal_fault BEFORE INSERT ON events \
         WHEN NEW.category = 'turn_terminal' \
         BEGIN SELECT RAISE(ABORT, 'fixture terminal fault'); END;",
    )
    .expect("the terminal fault");

    let outcome = fixture
        .harness
        .run_once(
            fixture.identity.clone().with_turn(TURN),
            "submission:terminal-fault-children",
            &json!({"text": "start two children"}),
            fixture.control(),
        )
        .await;
    assert!(
        outcome.is_err(),
        "a terminal that cannot be written cannot report success: {outcome:?}"
    );

    let children = fixture
        .harness
        .store()
        .task_children(TURN)
        .expect("children");
    assert_eq!(
        children.len(),
        2,
        "the turn started exactly two children: {children:?}"
    );
    let plain_id = children
        .iter()
        .find(|row| !row.detached)
        .expect("the plain sibling's row")
        .task_id
        .clone();
    let detached_id = children
        .iter()
        .find(|row| row.detached)
        .expect("the detached sibling's row")
        .task_id
        .clone();

    wait_until(
        "the failed turn's sweep reaps the plain sibling",
        std::time::Duration::from_secs(30),
        || {
            fixture
                .harness
                .store()
                .task_children(TURN)
                .is_ok_and(|rows| {
                    rows.iter()
                        .any(|row| row.task_id == plain_id && row.state == "settled")
                })
        },
    );
    let results = fixture.harness.store().task_results(TURN).expect("results");
    assert_eq!(
        results
            .iter()
            .filter(|result| result.task_id == plain_id)
            .count(),
        1,
        "the plain sibling is recorded once: {results:?}"
    );
    assert!(
        results.iter().all(|result| result.task_id != detached_id),
        "the detached sibling is left alone: {results:?}"
    );
    let kept = fixture
        .harness
        .store()
        .task_children(TURN)
        .expect("children")
        .into_iter()
        .find(|row| row.task_id == detached_id)
        .expect("the detached sibling's row");
    assert_ne!(
        kept.state, "settled",
        "the detached child outlives the turn: {kept:?}"
    );
    assert!(
        fixture.harness.tasks().pool(TURN).is_some(),
        "the pool is kept for the detached child that can still spend it"
    );

    // Stop the detached child: the pool it was kept for is reclaimed, once. Only a child that is
    // **still live** is stopped here — a child that settled on its own in the window since the row
    // was read has already produced the outcome this stop would ask for, and cancelling it would
    // be a second, conflicting fact about the same work. That settlement is also why the service
    // can no longer answer the cancel: once the last child settles, the parent's in-process state
    // is dropped, and a cancel against it answers `UnknownTask` rather than pretending to stop
    // something that is already gone.
    let still_live = fixture
        .harness
        .store()
        .task_children(TURN)
        .expect("children")
        .into_iter()
        .find(|row| row.task_id == detached_id)
        .is_some_and(|row| row.state != "settled" && row.state != "unknown");
    if still_live {
        // Best effort on purpose: a child that settles between this check and the request is the
        // result the test wants, not a failure to stop it.
        if let Err(error) = fixture
            .harness
            .tasks()
            .cancel_child(
                TURN,
                &fixture.identity.session_id,
                &detached_id,
                "the test is done",
            )
            .await
        {
            eprintln!("the detached child settled before it could be stopped: {error}");
        }
    }
    wait_until(
        "the failed turn's pool is reclaimed once its last child is gone",
        std::time::Duration::from_secs(30),
        || fixture.harness.tasks().pool(TURN).is_none(),
    );
    let results = fixture.harness.store().task_results(TURN).expect("results");
    assert_eq!(
        results
            .iter()
            .filter(|result| result.task_id == detached_id)
            .count(),
        1,
        "the detached child is recorded once, when it is stopped: {results:?}"
    );
    assert_eq!(
        pool_reclamations(fixture.harness.store(), TURN),
        1,
        "the pool is reclaimed exactly once"
    );
    reviewer.close(std::time::Duration::from_secs(30));
}

/// Normal, Stop and the review panic each record one result per child and reclaim one pool.
///
/// Three different exits reach the same two obligations. A sweep that ran twice, an `end_turn`
/// that was skipped, or a stop path that settled a child a second time shows up here: two result
/// rows, no `task_budget` row, or a pool that outlives the turn.
#[tokio::test(flavor = "multi_thread")]
async fn every_exit_records_one_result_per_child_and_reclaims_one_pool() {
    let _hook = review_panic_hook().await;
    for case in ["normal", "stop", "panic"] {
        let label = format!("exits-{case}");
        let turn = format!("turn:exit-{case}");
        let mut reviewer = ReviewerEndpoint::holding();
        let (fixture, goal_id) = model_created_evaluator_goal(
            &label,
            &format!("goal:exit-{case}"),
            json!([artifact_criterion("file", "report.txt")]),
            Some(reviewer.url()),
        );
        let mut script = vec![write_report_turn(&fixture)];
        if case == "panic" {
            // The review runs after the terminal and only over a quiescent turn. A child still
            // running would make the terminal non-quiescent, the review would never be asked,
            // and this case would test nothing. The child — and its result row — belong to the
            // normal and Stop cases.
            script.push(ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({"goalId": goal_id, "status": "submit_review", "evidence": "audit only"}),
                delay_ms: None,
            }]));
        } else {
            script.push(ScriptedTurn::tool_use(vec![plain_child_spawn(
                "a plain sibling the turn's end has to collect",
            )]));
        }
        script.push(ScriptedTurn::text("The work is done."));
        let fixture = with_turn_script(fixture, Script::new(script));

        let identity = fixture.identity.clone().with_turn(&turn);
        let submission = format!("submission:exit-{case}");
        let payload = json!({"text": "do the work"});
        match case {
            "stop" => {
                let cancel = CancelToken::new();
                let control = TurnControl {
                    cancel: cancel.clone(),
                    display: Arc::new(NullDisplay),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                };
                let harness = fixture.harness.clone();
                let submission = submission.clone();
                let payload = payload.clone();
                let run = tokio::spawn(async move {
                    harness
                        .run_once(identity, &submission, &payload, control)
                        .await
                });
                reviewer.next_request(std::time::Duration::from_secs(60));
                cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
                tokio::time::timeout(std::time::Duration::from_secs(60), run)
                    .await
                    .expect("the stopped turn returns")
                    .expect("the stopped turn task did not panic")
                    .expect("the stopped turn reports its outcome");
            }
            "panic" => {
                let _stage = PanicAtReview::new(&turn);
                let harness = fixture.harness.clone();
                let run = tokio::spawn(async move {
                    harness
                        .run_once(identity, &submission, &payload, ordinary_turn_control())
                        .await
                });
                let joined = tokio::time::timeout(std::time::Duration::from_secs(60), run)
                    .await
                    .expect("the panicked turn returns");
                let panic = joined.expect_err("the injected panic unwinds the turn");
                assert!(panic.is_panic(), "{case}: {panic}");
            }
            _ => {
                tokio::time::timeout(
                    std::time::Duration::from_secs(60),
                    fixture.harness.run_once(
                        identity,
                        &submission,
                        &payload,
                        ordinary_turn_control(),
                    ),
                )
                .await
                .expect("the normal turn returns")
                .expect("the normal turn runs");
            }
        }

        wait_until(
            &format!("{case}: the turn's pool is reclaimed"),
            std::time::Duration::from_secs(30),
            || fixture.harness.tasks().pool(&turn).is_none(),
        );
        if case != "panic" {
            let children = fixture
                .harness
                .store()
                .task_children(&turn)
                .expect("children");
            let plain_id = children
                .iter()
                .find(|row| !row.detached && row.allowed_paths.is_empty())
                .unwrap_or_else(|| panic!("{case}: the plain sibling's row: {children:?}"))
                .task_id
                .clone();
            let results = fixture
                .harness
                .store()
                .task_results(&turn)
                .expect("results");
            assert_eq!(
                results
                    .iter()
                    .filter(|result| result.task_id == plain_id)
                    .count(),
                1,
                "{case}: one result row for the plain child: {results:?}"
            );
        }
        assert_eq!(
            pool_reclamations(fixture.harness.store(), &turn),
            1,
            "{case}: the pool is reclaimed exactly once"
        );
        reviewer.close(std::time::Duration::from_secs(30));
    }
}
