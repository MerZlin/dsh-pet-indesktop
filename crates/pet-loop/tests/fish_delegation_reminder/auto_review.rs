use super::*;
use pet_kernel::event::TerminalState;
use pet_kernel::ports::ProviderErrorClass;
use pet_loop::{
    AttachmentKind, FishReviewPort, FishReviewRequest, SteeringInput, SteeringQueue,
    SteeringReceipt, SteeringStatus, TurnAttachment,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Case {
    Success,
    Off,
    Read,
    Spawn,
    Child,
    Cancel,
    Error,
    Empty,
    Timeout,
    Tight,
}

#[derive(Debug)]
struct Reviewer {
    case: Case,
    requests: Mutex<Vec<FishReviewRequest>>,
}

impl FishReviewPort for Reviewer {
    fn review(&self, request: FishReviewRequest) -> BoxFut<'_, Result<Option<String>, String>> {
        self.requests.lock().unwrap().push(request);
        Box::pin(async move {
            match self.case {
                Case::Error => Err("pool refused".into()),
                Case::Empty => Ok(None),
                Case::Timeout => std::future::pending().await,
                _ => Ok(Some("review: missing date".into())),
            }
        })
    }
}

async fn check(case: Case) {
    let root = temp_root("review");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let mut script = vec![write_call(&target, "hello")];
    match case {
        Case::Read => {
            std::fs::write(&target, "seed").unwrap();
            script = vec![read_call(&target)];
        }
        Case::Spawn => script.push(outcome(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: 0,
                tool_name: "task.spawn".into(),
                arguments: json!({"task":"check"}),
            }],
        )),
        Case::Success => script.push(write_call(&target, "hello again")),
        _ => {}
    }
    script.push(text("draft"));
    let before = script.len();
    script.push(text("corrected"));
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        script,
    ));
    let port = Arc::new(Reviewer {
        case,
        requests: Mutex::new(Vec::new()),
    });
    let mut config = LoopConfig {
        fish_school_enabled: case != Case::Off,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    if case == Case::Tight {
        config.budget.max_model_requests = Some(3);
    }
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let backend = if case == Case::Child {
        "backend:child"
    } else {
        "backend:local-harness"
    };
    let request = request_for_backend(
        &store,
        "turn:review",
        "submission:review",
        "write the note",
        backend,
    );
    let control = control();
    if case == Case::Cancel {
        control
            .cancel
            .cancel("user_cancelled", "2026-12-18T00:00:00.000Z");
    }
    let report = runner.run_turn(request, control).await.unwrap();
    let calls = port.requests.lock().unwrap();
    let notes = note_texts(&store);
    match case {
        Case::Success | Case::Spawn => {
            assert_eq!(calls.len(), 1);
            assert_eq!(calls[0].identity.session_id, SESSION);
            assert_eq!(calls[0].identity.branch_id, BRANCH);
            assert_eq!(calls[0].identity.turn_id.as_deref(), Some("turn:review"));
            assert_eq!(calls[0].user_intent, "write the note");
            assert_eq!(calls[0].changed_paths.len(), 1);
            assert!(calls[0].changed_paths[0].ends_with("note.txt"));
            assert_eq!(provider.request_count(), before + 1);
            let requests = provider.requests.lock().unwrap();
            assert!(requests[before]
                .messages
                .iter()
                .any(|m| m.text.contains("review: missing date")));
            assert_eq!(report.answer, "corrected");
            assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
        }
        Case::Error | Case::Timeout | Case::Empty | Case::Tight => {
            assert_eq!(calls.len(), usize::from(case != Case::Tight));
            assert_eq!(provider.request_count(), before);
            assert_eq!(report.answer, "draft");
            assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
            assert_eq!(
                notes
                    .iter()
                    .filter(|n| n.contains("Automatic review incomplete"))
                    .count(),
                1,
                "{notes:?}"
            );
        }
        _ => {
            assert!(calls.is_empty(), "{case:?}");
            if case == Case::Cancel {
                assert_eq!(report.terminal_state, TerminalState::Cancelled);
            } else {
                assert_eq!(provider.request_count(), before);
            }
        }
    }
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test]
async fn successful_writes_get_one_review_and_one_new_answer() {
    check(Case::Success).await;
}

#[tokio::test]
async fn off_read_spawn_child_and_cancel_skip_the_port() {
    for case in [Case::Off, Case::Read, Case::Child, Case::Cancel] {
        check(case).await;
    }
}

#[tokio::test]
async fn a_refused_spawn_does_not_stand_in_for_a_review() {
    check(Case::Spawn).await;
}

#[tokio::test]
async fn refused_empty_or_underfunded_review_keeps_the_draft() {
    for case in [Case::Error, Case::Empty, Case::Tight] {
        check(case).await;
    }
}

#[tokio::test(start_paused = true)]
async fn hung_review_times_out_once_and_keeps_the_draft() {
    check(Case::Timeout).await;
}

#[derive(Debug)]
struct StaticReview {
    output: &'static str,
    requests: Mutex<Vec<FishReviewRequest>>,
}

impl FishReviewPort for StaticReview {
    fn review(&self, request: FishReviewRequest) -> BoxFut<'_, Result<Option<String>, String>> {
        self.requests.lock().unwrap().push(request);
        Box::pin(async move { Ok(Some(self.output.to_string())) })
    }
}

#[derive(Debug)]
struct ReviewAware {
    limits: ModelLimits,
    work: Mutex<std::collections::VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
    checkpoint_reply: &'static str,
    checkpoint_replies: Mutex<std::collections::VecDeque<&'static str>>,
    capabilities: ModelCapabilities,
    checkpoint_failure: Mutex<Option<ProviderError>>,
    gate: Option<(usize, Arc<tokio::sync::Notify>, Arc<tokio::sync::Notify>)>,
}

impl ReviewAware {
    fn new(work: Vec<ProviderOutcome>, checkpoint_reply: &'static str) -> ReviewAware {
        let limits = ModelLimits::declared(131_072, 4_096).unwrap();
        ReviewAware {
            limits,
            work: Mutex::new(work.into()),
            requests: Mutex::new(Vec::new()),
            checkpoint_reply,
            checkpoint_replies: Mutex::new([checkpoint_reply].into()),
            capabilities: ModelCapabilities::declared(
                limits,
                CapabilityState::Unsupported,
                CapabilityState::Supported,
                CapabilityState::Unknown,
            ),
            checkpoint_failure: Mutex::new(None),
            gate: None,
        }
    }

    fn fail_checkpoint_once(&mut self, error: ProviderError) {
        self.checkpoint_failure = Mutex::new(Some(error));
    }

    fn set_checkpoint_replies(&mut self, replies: Vec<&'static str>) {
        self.checkpoint_replies = Mutex::new(replies.into());
    }

    fn gate_at(&mut self, index: usize) -> (Arc<tokio::sync::Notify>, Arc<tokio::sync::Notify>) {
        let started = Arc::new(tokio::sync::Notify::new());
        let release = Arc::new(tokio::sync::Notify::new());
        self.gate = Some((index, Arc::clone(&started), Arc::clone(&release)));
        (started, release)
    }

    fn request_count(&self) -> usize {
        self.requests.lock().expect("requests").len()
    }
}

impl Provider for ReviewAware {
    fn provider_id(&self) -> &str {
        "provider:review-aware"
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
        let index = {
            let mut requests = self.requests.lock().expect("requests");
            requests.push(request.clone());
            requests.len() - 1
        };
        Box::pin(async move {
            if let Some((gate_index, started, release)) = &self.gate {
                if *gate_index == index {
                    started.notify_one();
                    release.notified().await;
                }
            }
            let checkpoint = request
                .messages
                .iter()
                .any(|message| message.text.contains("Act as the turn's stop checkpoint"));
            if checkpoint {
                if let Some(error) = self
                    .checkpoint_failure
                    .lock()
                    .expect("checkpoint failure")
                    .take()
                {
                    return Err(error);
                }
            }
            let outcome = if checkpoint {
                let reply = {
                    let mut replies = self.checkpoint_replies.lock().expect("checkpoint script");
                    if replies.len() > 1 {
                        replies.pop_front().unwrap_or(self.checkpoint_reply)
                    } else {
                        replies.front().copied().unwrap_or(self.checkpoint_reply)
                    }
                };
                text(reply)
            } else {
                self.work
                    .lock()
                    .expect("work script")
                    .pop_front()
                    .expect("parent work turn")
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

fn offer_user_steering(
    store: &Store,
    turn_id: &str,
    submission_id: &str,
    text: &str,
    steering: &SharedSteering,
) {
    let accepted = request_for(store, turn_id, submission_id, text);
    let receipt = accepted.receipt;
    let steering_receipt = SteeringReceipt {
        submission_id: submission_id.to_string(),
        accepted_at: receipt.accepted_at.clone(),
        target_turn_id: receipt.turn_id.clone(),
        status: SteeringStatus::Accepted,
        reason: None,
    };
    assert!(steering.offer(SteeringInput {
        submission_id: submission_id.to_string(),
        receipt,
        text: text.to_string(),
        steering_receipt,
    }));
}

#[tokio::test(flavor = "multi_thread")]
async fn long_user_input_reaches_the_reviewer_without_middle_truncation() {
    let root = temp_root("review-long");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let content = format!(
        "begin {} MIDDLE_FACT_7f3c {} end",
        "x".repeat(5000),
        "y".repeat(5000)
    );
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "hello"),
            text("draft"),
            text("corrected"),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider, &workspace, &root, config);
    runner
        .run_turn(
            request_for(
                &store,
                "turn:review-long",
                "submission:review-long",
                &content,
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0].user_intent, content);
    assert!(
        calls[0].user_intent.contains("MIDDLE_FACT_7f3c"),
        "the complete original input including its middle fact reaches the reviewer"
    );
    assert!(calls[0].user_steering.is_empty());
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn accepted_original_user_text_is_preferred_over_composed_request_content() {
    let root = temp_root("review-original");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![write_call(&target, "hello"), text("draft")],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider, &workspace, &root, config);
    let mut request = request_for(
        &store,
        "turn:review-original",
        "submission:review-original",
        "HOST BACKGROUND composed text that must not pose as the original",
    );
    request.source_kind = Some(pet_kernel::SourceKind::Ui);
    runner
        .run_turn_with_original(request, control(), Some("accepted original request"))
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0].user_intent, "accepted original request");
    assert!(calls[0].user_intent_is_original);
    assert!(
        calls[0].delivery_checks.is_none(),
        "no Plan or no checks keeps reviewer inputs unchanged"
    );
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn real_user_steering_is_preserved_for_the_reviewer() {
    let root = temp_root("review-steering");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "hello"),
            text("draft"),
            text("corrected"),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider, &workspace, &root, config);
    let request = request_for(
        &store,
        "turn:review-steering",
        "submission:review-steering",
        "write the note",
    );
    let steering = Arc::new(SharedSteering::new());
    let steering_inputs = [
        ("submission:steer-1", "do A"),
        ("submission:steer-2", "do B"),
        ("submission:steer-3", "do A"),
    ];
    for (submission_id, steering_text) in steering_inputs {
        let payload = json!({"text": steering_text});
        let dedup = DedupKey::from_identity(&request.identity, submission_id);
        let receipt_id = pet_store::derive_receipt_id(&dedup);
        let receipt = match store
            .accept_submission(&dedup, &payload, &receipt_id, None)
            .unwrap()
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("fresh steering is accepted"),
        };
        steering.push(pet_loop::SteeringInput {
            submission_id: submission_id.to_string(),
            steering_receipt: pet_loop::SteeringReceipt {
                submission_id: submission_id.to_string(),
                accepted_at: receipt.accepted_at.clone(),
                target_turn_id: request.identity.turn_id.clone(),
                status: pet_loop::SteeringStatus::Accepted,
                reason: None,
            },
            receipt,
            text: steering_text.to_string(),
        });
    }
    let mut control = control();
    control.steering = steering;
    runner.run_turn(request, control).await.unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0].user_intent, "write the note");
    assert_eq!(
        calls[0].user_steering,
        vec![
            ("submission:steer-1".to_string(), "do A".to_string()),
            ("submission:steer-2".to_string(), "do B".to_string()),
            ("submission:steer-3".to_string(), "do A".to_string()),
        ],
        "real steering is recorded by submission id in admission order without text dedupe"
    );
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_workspace_edit_after_review_gets_a_fresh_automatic_review() {
    let root = temp_root("review-version");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "first"),
            text("draft"),
            text(
                r#"{"status":"continue","reason":"F1 confirmed","next_step":"fix F1: write the second version","source":"review","findingIds":["F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"date is missing"}]}"#,
            ),
            write_call(&target, "second"),
            text("second draft"),
            text(
                r#"{"status":"done","reason":"no material gap","adjudications":[{"findingId":"F1","decision":"rejected","reason":"date is now present"}]}"#,
            ),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the date is missing","evidence":"note.txt:1","nextCheck":"check note.txt"}],"unchecked":[],"nextCheck":["open note.txt"]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider, &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-version",
                "submission:review-version",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(
        port.requests.lock().unwrap().len(),
        2,
        "a workspace edit after the first review creates a new reviewed candidate version"
    );
    assert_eq!(report.answer, "second draft");
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "second");
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_suggestion_finding_cannot_open_parent_action_before_adjudication() {
    let root = temp_root("review-suggestion");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(ReviewAware::new(
        vec![
            write_call(&target, "hello"),
            text("draft"),
            write_call(&target, "must not run"),
            text("must not run either"),
        ],
        r#"{"status":"done","reason":"no material gap","adjudications":[{"findingId":"F1","decision":"rejected","reason":"optional style suggestion"}]}"#,
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"no_gap","findings":[{"id":"F1","kind":"suggestion","claim":"add a footer to the note","evidence":"style advice","nextCheck":"consider a footer"}],"unchecked":[],"nextCheck":["consider a footer"]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-suggestion",
                "submission:review-suggestion",
                "write the note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(
        report.answer, "draft",
        "suggestion adjudication suppresses the direct write action"
    );
    assert_eq!(
        provider.request_count(),
        3,
        "two work requests plus the mandatory adjudication; no direct-write round"
    );
    let requests = provider.requests.lock().unwrap();
    let adjudication = requests[2].messages.last().unwrap();
    assert!(
        adjudication.text.contains("adjudications") && adjudication.text.contains("suggestion"),
        "the mandatory adjudication receives findings and contract: {}",
        adjudication.text
    );
    drop(requests);
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "hello");
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn same_content_rewrite_does_not_create_a_new_review_candidate() {
    let root = temp_root("review-same-content");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "hello"),
            text("draft"),
            text(
                r#"{"status":"continue","reason":"F1 confirmed","next_step":"rewrite with the same content","source":"review","findingIds":["F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"date missing"}]}"#,
            ),
            write_call(&target, "hello"),
            text("final"),
            text(
                r#"{"status":"done","reason":"no material gap","adjudications":[{"findingId":"F1","decision":"rejected","reason":"same candidate"}]}"#,
            ),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the date is missing","evidence":"note.txt:1","nextCheck":"check note.txt"}],"unchecked":[],"nextCheck":["open note.txt"]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-same-content",
                "submission:review-same-content",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(
        port.requests.lock().unwrap().len(),
        1,
        "rewriting identical bytes does not invalidate the reviewed candidate"
    );
    assert_eq!(report.answer, "final");
    assert!(
        provider.requests.lock().unwrap()[3]
            .messages
            .iter()
            .any(|message| message.text.contains("rewrite with the same content")),
        "the default no-checkpoint path also reopens the closed steering queue"
    );
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "hello");
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_confirmed_observed_finding_can_queue_one_rework_step() {
    let root = temp_root("review-confirmed");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "hello"),
            text("draft"),
            text(r#"{"status":"done","reason":"looks complete"}"#),
            text(
                r#"{"status":"continue","reason":"F1 is confirmed","next_step":"fix F1: add the date","source":"review","findingIds":["F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"observed gap"}]}"#,
            ),
            text("final after rework"),
            text(r#"{"status":"done","reason":"complete"}"#),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the date is missing","evidence":"note.txt:1","nextCheck":"add the date"}],"unchecked":[],"nextCheck":["open note.txt"]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        turn_checkpoints: true,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-confirmed",
                "submission:review-confirmed",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "final after rework");
    assert!(
        provider.requests.lock().unwrap()[4]
            .messages
            .iter()
            .any(|message| message.text.contains("fix F1: add the date")),
        "the adjudicated next_step must reach the rework request after the steering queue closed"
    );
    assert_eq!(
        provider.request_count(),
        6,
        "ordinary checkpoint and mandatory review adjudication are separate calls"
    );
    assert_eq!(port.requests.lock().unwrap().len(), 1);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn review_rework_budget_wrapup_does_not_deliver_the_rejected_draft() {
    let root = temp_root("review-rework-budget");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(ReviewAware::new(
        vec![
            write_call(&target, "old"),
            text("obsolete draft"),
            write_call(&target, "fixed"),
            write_call(&target, "fixed"),
            text("fresh wrap-up"),
        ],
        r#"{"status":"continue","reason":"F1 confirmed","next_step":"fix the note","source":"review","findingIds":["F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"observed gap"}]}"#,
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the note is wrong","evidence":"note.txt:1","nextCheck":"fix note.txt"}],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let mut config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port),
        environment_tail: false,
        ..LoopConfig::default()
    };
    config.budget.max_model_requests = Some(5);
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-rework-budget",
                "submission:review-rework-budget",
                "write a correct note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "fresh wrap-up");
    assert_eq!(provider.request_count(), 6);
    assert_eq!(std::fs::read_to_string(target).unwrap(), "fixed");
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn review_adjudication_token_exhaustion_wraps_instead_of_delivering_the_local_old_draft() {
    let root = temp_root("review-token-wrapup");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(ReviewAware::new(
        vec![
            write_call(&target, "fixed"),
            text("obsolete local draft"),
            text("fresh token wrap-up"),
        ],
        r#"{"status":"continue","reason":"F1 confirmed","next_step":"fix the note","source":"review","findingIds":["F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"observed gap"}]}"#,
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the note is wrong","evidence":"note.txt:1","nextCheck":"fix note.txt"}],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let mut config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port),
        environment_tail: false,
        ..LoopConfig::default()
    };
    config.budget.max_tokens = Some(45);
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-token-wrapup",
                "submission:review-token-wrapup",
                "write a correct note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "fresh token wrap-up");
    let delivery = store
        .read_all_events(SESSION, BRANCH)
        .unwrap()
        .into_iter()
        .rfind(|event| event.category == Category::Delivery)
        .expect("delivery event");
    let digest = delivery.payload["contentRef"]["digest"].as_str().unwrap();
    assert_eq!(
        String::from_utf8(store.get_blob(digest).unwrap()).unwrap(),
        "fresh token wrap-up",
        "the durable delivery and TurnReport must name the same new answer"
    );
    let records = adjudication_records(&store);
    assert_eq!(records.len(), 1, "{records:?}");
    let record = &records[0];
    assert_eq!(record["status"], "blocked", "{record}");
    assert_eq!(record["outcome"], "budget_exhausted", "{record}");
    assert!(record["nextStep"].is_null(), "{record}");
    assert_eq!(record["findingIds"], json!([]), "{record}");
    assert!(record["source"].is_null(), "{record}");
    assert_eq!(record["proposed"]["status"], "continue", "{record}");
    assert_eq!(record["proposed"]["findingIds"], json!(["F1"]), "{record}");
    assert_eq!(record["proposed"]["nextStep"], "fix the note", "{record}");
    assert_eq!(
        record["adjudications"][0]["decision"], "confirmed",
        "{record}"
    );
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn real_steering_invalidates_the_previous_answer_before_a_budget_wrapup() {
    let root = temp_root("real-steering-wrapup");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let mut provider_impl = ReviewAware::new(
        vec![
            text("obsolete draft"),
            write_call(&target, "fixed"),
            write_call(&target, "fixed"),
            text("fresh answer after steering"),
        ],
        r#"{"status":"done","reason":"complete"}"#,
    );
    let (started, release) = provider_impl.gate_at(0);
    let provider = Arc::new(provider_impl);
    let mut config = LoopConfig {
        environment_tail: false,
        ..LoopConfig::default()
    };
    config.budget.max_model_requests = Some(3);
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let steering = SharedSteering::new();
    let turn_control = TurnControl {
        steering: Arc::new(steering.clone()),
        ..control()
    };
    let request = request_for(
        &store,
        "turn:real-steering",
        "submission:real-steering",
        "write the first version",
    );
    let turn = tokio::spawn(async move { runner.run_turn(request, turn_control).await.unwrap() });
    started.notified().await;
    offer_user_steering(
        &store,
        "turn:real-steering",
        "submission:user-new-direction",
        "replace the first version",
        &steering,
    );
    release.notify_one();
    let report = turn.await.unwrap();
    assert_eq!(report.answer, "fresh answer after steering");
    assert_eq!(provider.request_count(), 4);
    assert_eq!(std::fs::read_to_string(target).unwrap(), "fixed");
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn length_recovery_observes_steering_before_accepting_the_recovered_answer() {
    let root = temp_root("length-steering");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let mut provider_impl = ReviewAware::new(
        vec![
            outcome(FinishReason::Length, "obsolete recovered draft", Vec::new()),
            text("obsolete recovered draft"),
            text("answer after the length-time steering"),
        ],
        r#"{"status":"done","reason":"complete"}"#,
    );
    let (started, release) = provider_impl.gate_at(1);
    let provider = Arc::new(provider_impl);
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    let steering = SharedSteering::new();
    let turn_control = TurnControl {
        steering: Arc::new(steering.clone()),
        ..control()
    };
    let request = request_for(
        &store,
        "turn:length-steering",
        "submission:length-steering",
        "write an answer",
    );
    let turn = tokio::spawn(async move { runner.run_turn(request, turn_control).await.unwrap() });
    started.notified().await;
    offer_user_steering(
        &store,
        "turn:length-steering",
        "submission:length-new-direction",
        "NEW_LENGTH_DIRECTION",
        &steering,
    );
    release.notify_one();
    let report = turn.await.unwrap();
    assert_eq!(report.answer, "answer after the length-time steering");
    let requests = provider.requests.lock().unwrap();
    assert!(requests[2]
        .messages
        .iter()
        .any(|message| message.text.contains("NEW_LENGTH_DIRECTION")));
    drop(requests);
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn checkpoint_overflow_still_observes_steering_before_a_budget_wrapup() {
    let root = temp_root("checkpoint-overflow-steering");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let mut provider_impl = ReviewAware::new(
        vec![
            text("obsolete draft"),
            write_call(&target, "fixed"),
            write_call(&target, "fixed"),
            text("fresh answer after checkpoint overflow"),
        ],
        r#"{"status":"done","reason":"complete"}"#,
    );
    provider_impl.fail_checkpoint_once(ProviderError::new(
        ProviderErrorClass::Transport,
        "context window exceeded for this checkpoint",
    ));
    let (started, release) = provider_impl.gate_at(1);
    let provider = Arc::new(provider_impl);
    let mut config = LoopConfig {
        environment_tail: false,
        turn_checkpoints: true,
        ..LoopConfig::default()
    };
    config.budget.max_model_requests = Some(4);
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let steering = SharedSteering::new();
    let turn_control = TurnControl {
        steering: Arc::new(steering.clone()),
        ..control()
    };
    let request = request_for(
        &store,
        "turn:checkpoint-overflow",
        "submission:checkpoint-overflow",
        "write the first answer",
    );
    let turn = tokio::spawn(async move { runner.run_turn(request, turn_control).await.unwrap() });
    started.notified().await;
    offer_user_steering(
        &store,
        "turn:checkpoint-overflow",
        "submission:overflow-new-direction",
        "replace the first answer",
        &steering,
    );
    release.notify_one();
    let report = turn.await.unwrap();
    assert_eq!(report.answer, "fresh answer after checkpoint overflow");
    assert_eq!(provider.request_count(), 5);
    assert_eq!(std::fs::read_to_string(target).unwrap(), "fixed");
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_valid_continue_that_hits_the_budget_does_not_reuse_the_old_answer() {
    let root = temp_root("checkpoint-budget-wrapup");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let provider = Arc::new(ReviewAware::new(
        vec![text("obsolete draft"), text("fresh budget wrap-up")],
        r#"{"status":"continue","reason":"more work is needed","next_step":"revise the answer","source":"user"}"#,
    ));
    let mut config = LoopConfig {
        environment_tail: false,
        turn_checkpoints: true,
        ..LoopConfig::default()
    };
    config.budget.max_model_requests = Some(2);
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:checkpoint-budget",
                "submission:checkpoint-budget",
                "write a complete answer",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "fresh budget wrap-up");
    assert_eq!(provider.request_count(), 3);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn user_steering_supersedes_a_stale_checkpoint_even_with_optional_plan_checks() {
    let root = temp_root("checkpoint-stale-step");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let mut provider_impl = ReviewAware::new(
        vec![
            plan_update_call(json!([{
                "id":"O1","requirement":"optional footer","required":false,"status":"pending"
            }])),
            text("obsolete draft"),
            text("answer after the new user direction"),
        ],
        r#"{"status":"done","reason":"complete"}"#,
    );
    provider_impl.set_checkpoint_replies(vec![
        r#"{"status":"continue","reason":"old goal needs X","next_step":"STALE_MACHINE_STEP_X","source":"user"}"#,
        r#"{"status":"done","reason":"complete"}"#,
    ]);
    let (started, release) = provider_impl.gate_at(2);
    let provider = Arc::new(provider_impl);
    let config = LoopConfig {
        environment_tail: false,
        turn_checkpoints: true,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let steering = SharedSteering::new();
    let turn_control = TurnControl {
        steering: Arc::new(steering.clone()),
        ..control()
    };
    let request = request_for(
        &store,
        "turn:checkpoint-stale",
        "submission:checkpoint-stale",
        "do the original goal",
    );
    let turn = tokio::spawn(async move { runner.run_turn(request, turn_control).await.unwrap() });
    started.notified().await;
    offer_user_steering(
        &store,
        "turn:checkpoint-stale",
        "submission:user-new-goal",
        "NEW_USER_DIRECTION_Y",
        &steering,
    );
    release.notify_one();
    let report = turn.await.unwrap();
    assert_eq!(report.answer, "answer after the new user direction");
    let requests = provider.requests.lock().unwrap();
    let after_steering = requests[3]
        .messages
        .iter()
        .map(|message| message.text.as_str())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(after_steering.contains("NEW_USER_DIRECTION_Y"));
    assert!(!after_steering.contains("STALE_MACHINE_STEP_X"));
    drop(requests);
    let stale = DedupKey::from_identity(
        &Identity::new(
            PROFILE,
            INSTANCE,
            1,
            "backend:local-harness",
            SESSION,
            BRANCH,
        )
        .with_turn("turn:checkpoint-stale"),
        "submission:checkpoint-stale-checkpoint-2",
    );
    assert!(
        store.admission(&stale).unwrap().is_none(),
        "a superseded machine step must not leave a durable acceptance"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

struct BeforeDeliveryWriter {
    inner: Arc<dyn pet_kernel::ports::Tool>,
    path: String,
    content: String,
    fired: std::sync::atomic::AtomicBool,
}

impl std::fmt::Debug for BeforeDeliveryWriter {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("BeforeDeliveryWriter")
    }
}

impl pet_kernel::ports::Tool for BeforeDeliveryWriter {
    fn descriptor(&self) -> pet_kernel::ports::ToolDescriptor {
        let mut descriptor = self.inner.descriptor();
        descriptor.name = "test.before_delivery".to_string();
        descriptor.read_only = true;
        descriptor
    }
    fn prepare(
        &self,
        arguments: &serde_json::Value,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::PreparedCall, pet_kernel::ports::ToolError> {
        self.inner.prepare(arguments, ctx)
    }
    fn recheck(
        &self,
        prepared: &pet_kernel::ports::PreparedCall,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::RecheckOutcome, pet_kernel::ports::ToolError> {
        self.inner.recheck(prepared, ctx)
    }
    fn execute<'a>(
        &'a self,
        prepared: &'a pet_kernel::ports::PreparedCall,
        ctx: pet_kernel::ports::ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, pet_kernel::ports::ToolExecution> {
        self.inner.execute(prepared, ctx, cancel)
    }
    fn before_delivery<'a>(
        &'a self,
        _identity: &'a Identity,
    ) -> BoxFut<'a, Result<Option<ToolCallDraft>, String>> {
        Box::pin(async move {
            if self.fired.swap(true, std::sync::atomic::Ordering::SeqCst) {
                return Ok(None);
            }
            Ok(Some(ToolCallDraft {
                call_index: 0,
                tool_name: "fs.write".into(),
                arguments: json!({"path": self.path, "content": self.content}),
            }))
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_checkpoint_done_path_still_reviews_the_final_candidate_after_delivery_writes() {
    let root = temp_root("review-checkpoint-done");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let input = workspace.join("input.txt");
    let target = workspace.join("note.txt");
    std::fs::write(&input, "seed").unwrap();
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            read_call(&input),
            text(r#"{"status":"done","reason":"checkpoint answer"}"#),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let mut registry = pet_tools::registry(&workspace);
    let inner = registry.get("fs.write").expect("fs.write");
    registry.register(Arc::new(BeforeDeliveryWriter {
        inner,
        path: pet_kernel::paths::display_path(&target),
        content: "merged".into(),
        fired: std::sync::atomic::AtomicBool::new(false),
    }));
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    let mut config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        turn_checkpoints: true,
        ..LoopConfig::default()
    };
    config.progress.repeat_warning_thresholds = vec![1];
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        registry,
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:fish-reminder".to_string(),
            model_id: "model:fish-reminder".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..config
        },
    );
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-checkpoint-done",
                "submission:review-checkpoint-done",
                "read the input twice",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "checkpoint answer");
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "merged");
    assert_eq!(
        port.requests.lock().unwrap().len(),
        1,
        "the automatic review must cover the candidate after the delivery write even when the turn came from CheckpointDone"
    );
    let requests = provider.requests.lock().unwrap();
    let checkpoint = requests.last().expect("checkpoint request");
    assert!(
        checkpoint
            .messages
            .iter()
            .any(|message| message.text.contains("Act as the turn's stop checkpoint")),
        "the path exercised CheckpointDone: {checkpoint:?}"
    );
    drop(requests);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

fn plan_update_call(checks: serde_json::Value) -> ProviderOutcome {
    outcome(
        FinishReason::ToolUse,
        "",
        vec![ToolCallDraft {
            call_index: 0,
            tool_name: "plan.update".into(),
            arguments: json!({"items": [], "deliveryChecks": checks}),
        }],
    )
}

#[tokio::test(flavor = "multi_thread")]
async fn required_delivery_check_reaches_reviewer_and_checkpoint_without_promoting_verification() {
    let root = temp_root("review-plan-required");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            plan_update_call(json!([
                {"id":"D1","requirement":"deliver the date line","required":true,"status":"addressed","evidence":"model says note.txt has the date"}
            ])),
            write_call(&target, "hello"),
            text("draft"),
            text(r#"{"status":"done","reason":"checked D1 against note.txt","checkIds":["D1"]}"#),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        turn_checkpoints: true,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-plan-required",
                "submission:review-plan-required",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "draft");
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "an addressed check with model evidence is not independent verification"
    );
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1);
    let checks = calls[0]
        .delivery_checks
        .as_ref()
        .expect("required checks reach the reviewer");
    assert_eq!(checks["required"][0]["id"], "D1");
    assert_eq!(
        checks["required"][0]["requirement"],
        "deliver the date line"
    );
    assert_eq!(checks["required"][0]["status"], "addressed");
    assert_eq!(
        checks["required"][0]["evidence"],
        "model says note.txt has the date"
    );
    drop(calls);
    let requests = provider.requests.lock().unwrap();
    let checkpoint = requests
        .last()
        .expect("checkpoint request")
        .messages
        .last()
        .expect("checkpoint instruction");
    assert!(
        checkpoint.text.contains("D1")
            && checkpoint.text.contains("deliver the date line")
            && checkpoint.text.contains("model says note.txt has the date"),
        "required check reaches checkpoint: {}",
        checkpoint.text
    );
    drop(requests);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn optional_delivery_check_cannot_drive_continue() {
    let root = temp_root("review-plan-optional");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            plan_update_call(json!([
                {"id":"O1","requirement":"optional footer","required":false,"status":"pending"}
            ])),
            write_call(&target, "hello"),
            text("draft"),
            text(
                r#"{"status":"continue","reason":"optional footer missing","next_step":"add the optional footer","source":"check","checkIds":["O1"]}"#,
            ),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port),
        environment_tail: false,
        turn_checkpoints: true,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-plan-optional",
                "submission:review-plan-optional",
                "write a note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(
        report.answer, "draft",
        "an optional delivery check must not queue a rework step"
    );
    assert_eq!(
        provider.request_count(),
        4,
        "no rework round after the optional-check continue was rejected"
    );
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn plan_revision_invalidates_old_review_without_workspace_write() {
    let root = temp_root("review-plan-revision");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            plan_update_call(json!([
                {"id":"D1","requirement":"deliver the date line","required":true,"status":"pending"}
            ])),
            write_call(&target, "hello"),
            text("draft"),
            text(
                r#"{"status":"continue","reason":"F1 confirmed","next_step":"update the plan check evidence","source":"review","findingIds":["F1"],"checkIds":["D1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"date missing","checkIds":["D1"]}]}"#,
            ),
            plan_update_call(json!([
                {"id":"D1","requirement":"deliver the date line","required":true,"status":"addressed","evidence":"reviewed note.txt"}
            ])),
            text("final"),
            text(
                r#"{"status":"done","reason":"checked D1","checkIds":["D1"],"adjudications":[{"findingId":"F1","decision":"rejected","reason":"verified the date line"}]}"#,
            ),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the date is missing","evidence":"note.txt:1","nextCheck":"check note.txt"}],"unchecked":[],"nextCheck":["open note.txt"]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-plan-revision",
                "submission:review-plan-revision",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(
        port.requests.lock().unwrap().len(),
        2,
        "a Plan revision changing checks invalidates the previous review without a workspace write"
    );
    assert_eq!(report.answer, "final");
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "hello");
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_continued_turn_reviewer_receives_the_original_goal_and_reference_paths() {
    const PNG: &[u8] = &[
        0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44,
        0x52, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x08, 0x06, 0x00, 0x00, 0x00, 0x1F,
        0x15, 0xC4, 0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0x00,
        0x01, 0x00, 0x00, 0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00, 0x00, 0x00, 0x00, 0x49,
        0x45, 0x4E, 0x44, 0xAE, 0x42, 0x60, 0x82,
    ];
    let root = temp_root("review-continued-turn");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("reference.png"), PNG).unwrap();
    let target = workspace.join("note.txt");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };

    let first_provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![write_call(&target, "first"), text("first draft")],
    ));
    let first_runner = configured_runner(
        store.clone(),
        first_provider,
        &workspace,
        &root,
        config.clone(),
    );
    let mut first = request_for(
        &store,
        "turn:review-continued-first",
        "submission:review-continued-first",
        "build the original deliverable",
    );
    first.source_kind = Some(pet_kernel::SourceKind::Ui);
    first.attachments = vec![TurnAttachment {
        kind: AttachmentKind::Image,
        path: "reference.png".into(),
        bytes: PNG.len() as u64,
        sha256: Some(pet_kernel::canonical::sha256_digest(PNG)),
    }];
    first_runner
        .run_turn_with_original(first, control(), Some("build the original deliverable"))
        .await
        .unwrap();

    let second_provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![write_call(&target, "second"), text("second draft")],
    ));
    let second_runner =
        configured_runner(store.clone(), second_provider, &workspace, &root, config);
    second_runner
        .run_turn(
            request_for(
                &store,
                "turn:review-continued-second",
                "submission:review-continued-second",
                "improve it without losing the existing strengths",
            ),
            control(),
        )
        .await
        .unwrap();

    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 2);
    let continued = &calls[1];
    assert_eq!(continued.user_intent, "build the original deliverable");
    assert!(continued.user_intent_is_original);
    assert_eq!(continued.reference_paths, vec!["reference.png".to_string()]);
    assert!(
        continued
            .user_steering
            .iter()
            .any(|(_, text)| text == "improve it without losing the existing strengths"),
        "the later natural feedback belongs with the original goal: {:?}",
        continued.user_steering
    );
    drop(calls);
    drop(store);
    drop(second_runner);
    let _ = std::fs::remove_dir_all(root);
}

#[derive(Debug)]
struct SequenceReview {
    outputs: Mutex<std::collections::VecDeque<&'static str>>,
    requests: Mutex<Vec<FishReviewRequest>>,
}

impl FishReviewPort for SequenceReview {
    fn review(&self, request: FishReviewRequest) -> BoxFut<'_, Result<Option<String>, String>> {
        self.requests.lock().unwrap().push(request);
        let output = self.outputs.lock().unwrap().pop_front();
        Box::pin(async move { Ok(output.map(str::to_string)) })
    }
}

#[derive(Debug)]
struct IdleThenWork {
    limits: ModelLimits,
    turns: Mutex<std::collections::VecDeque<Option<ProviderOutcome>>>,
    requests: Mutex<Vec<ProviderRequest>>,
    partial_on_idle: bool,
}

impl Provider for IdleThenWork {
    fn provider_id(&self) -> &str {
        "provider:idle-then-work"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests.lock().unwrap().push(request);
        let outcome = self.turns.lock().unwrap().pop_front();
        Box::pin(async move {
            match outcome {
                Some(Some(outcome)) => {
                    if !outcome.text.is_empty() {
                        sink.on_text(&outcome.text);
                    }
                    for call in &outcome.tool_calls {
                        sink.on_tool_call(call.clone());
                    }
                    sink.on_usage(outcome.usage.clone());
                    Ok(outcome)
                }
                Some(None) | None => {
                    if self.partial_on_idle {
                        sink.on_text("partial draft");
                    }
                    tokio::select! {
                        _ = cancel.cancelled() => {
                            Err(ProviderError::new(
                                ProviderErrorClass::Transport,
                                "the idle provider acknowledged cancellation",
                            ))
                        }
                        _ = std::future::pending::<()>() => unreachable!(),
                    }
                }
            }
        })
    }
}

#[tokio::test(start_paused = true)]
async fn an_idle_failure_with_committed_work_gets_one_review_before_terminal() {
    let root = temp_root("review-idle-failure");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(IdleThenWork {
        limits: ModelLimits::declared(131_072, 4_096).unwrap(),
        requests: Mutex::new(Vec::new()),
        partial_on_idle: false,
        turns: Mutex::new([
            Some(write_call(&target, "first")),
            None,
            None,
            None,
            None,
            None,
            None,
            Some(text(
                r#"{"status":"continue","reason":"F1 confirmed","next_step":"fix the observed gap","source":"review","findingIds":["F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"the work has a real gap"}]}"#,
            )),
            Some(write_call(&target, "second")),
            Some(text("recovered draft")),
        ]
        .into_iter()
        .collect()),
    });
    let port = Arc::new(SequenceReview {
        outputs: Mutex::new([
            r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the deliverable has a real gap","evidence":"note.txt","nextCheck":"repair note.txt"}],"unchecked":[],"nextCheck":["repair note.txt"]}"#,
            r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
        ]
        .into_iter()
        .collect()),
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider,
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-idle-failure",
                "submission:review-idle-failure",
                "produce a sound deliverable",
            ),
            control(),
        )
        .await
        .unwrap();

    assert_eq!(port.requests.lock().unwrap().len(), 2);
    assert_eq!(report.answer, "recovered draft");
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "second");
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(start_paused = true)]
async fn midstream_silence_does_not_review_or_reopen_the_visible_partial_answer() {
    let root = temp_root("review-midstream-idle");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(IdleThenWork {
        limits: ModelLimits::declared(131_072, 4_096).unwrap(),
        requests: Mutex::new(Vec::new()),
        partial_on_idle: true,
        turns: Mutex::new(
            [Some(write_call(&target, "first")), None]
                .into_iter()
                .collect(),
        ),
    });
    let port = Arc::new(SequenceReview {
        outputs: Mutex::new(Default::default()),
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-midstream-idle",
                "submission:review-midstream-idle",
                "produce a sound deliverable",
            ),
            control(),
        )
        .await
        .unwrap();

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(port.requests.lock().unwrap().is_empty());
    assert_eq!(provider.requests.lock().unwrap().len(), 2);
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "first");
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn continued_review_excludes_verification_followups_from_user_steering() {
    let root = temp_root("review-machine-note-history");
    let workspace = root.join("workspace");
    let target = workspace.join("note.txt");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            text("draft one"),
            text("draft two"),
            text("draft three"),
            text("draft four"),
            write_call(&target, "revised"),
            text("revised answer"),
        ],
    ));
    let first_runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: false,
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    let mut first = request_for(
        &store,
        "turn:machine-note-first",
        "submission:machine-note-first",
        "build the original deliverable",
    );
    first.verification = Some(pet_kernel::VerifySpec {
        mode: pet_kernel::VerifyMode::Command,
        command: if cfg!(windows) {
            vec!["cmd".into(), "/c".into(), "exit 1".into()]
        } else {
            vec!["sh".into(), "-c".into(), "exit 1".into()]
        },
        cwd: workspace.clone(),
        expect_exit_code: 0,
        expect_file: None,
        expect_digest: None,
        artifacts: Vec::new(),
    });
    let first_report = first_runner.run_turn(first, control()).await.unwrap();
    assert_eq!(first_report.terminal_state, TerminalState::Failed);

    let port = Arc::new(SequenceReview {
        outputs: Mutex::new(
            [r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#]
                .into_iter()
                .collect(),
        ),
        requests: Mutex::new(Vec::new()),
    });
    let second_runner = configured_runner(
        store.clone(),
        provider,
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    second_runner
        .run_turn(
            request_for(
                &store,
                "turn:machine-note-second",
                "submission:machine-note-second",
                "improve it with real user feedback",
            ),
            control(),
        )
        .await
        .unwrap();

    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0].user_intent, "build the original deliverable");
    assert_eq!(
        calls[0].user_steering,
        vec![(
            "submission:machine-note-second".to_string(),
            "improve it with real user feedback".to_string(),
        )]
    );
    drop(calls);
    drop(store);
    drop(first_runner);
    drop(second_runner);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn legacy_machine_notes_without_application_source_are_not_user_steering() {
    for marker in [
        "near-request-limit",
        "output-limit-tool-call",
        "output-limit-reasoning-only",
        "malformed-tool-call",
        "verification-followup",
    ] {
        let submission_id = format!("submission:legacy-turn-{marker}-1");
        let payload = json!({"sourceKind": "cli"});
        assert!(
            pet_loop::recovery::SteeringOrigin::classify(&submission_id, Some(&payload))
                .is_machine(),
            "legacy machine note was misclassified as user steering: {submission_id}"
        );
    }
}

fn long_real_shape_review_report(tail: &str) -> String {
    format!(
        concat!(
            r#"{{"verdict":"unverified","findings":["#,
            r#"{{"kind":"observed","claim":"F1 首帧与真实浏览器未验证","evidence":"README.md:1 {}","nextCheck":"重跑探针"}},"#,
            r#"{{"kind":"suggestion","claim":"{}","evidence":"{}","nextCheck":"{}"}}"#,
            r#"],"unchecked":["真实浏览器未验证"],"nextCheck":["{}"],"verdict":"unverified"}}"#
        ),
        "证".repeat(200),
        "可选打磨".repeat(400),
        "审美偏好".repeat(400),
        tail,
        tail,
    )
}

fn note_text_of(store: &Store, event: &pet_kernel::event::EventEnvelope) -> String {
    event.payload["contentRef"]["digest"]
        .as_str()
        .and_then(|digest| store.get_blob(digest).ok())
        .map(|bytes| String::from_utf8_lossy(&bytes).into_owned())
        .unwrap_or_default()
}

#[derive(Default)]
struct RecordingDisplay {
    diagnostics: Mutex<Vec<(String, String)>>,
}

impl pet_loop::DisplaySink for RecordingDisplay {
    fn display(&self, _update: pet_loop::DisplayUpdate<'_>) {}

    fn diagnostic(&self, _identity: &pet_kernel::Identity, kind: &str, note: &str) {
        self.diagnostics
            .lock()
            .unwrap()
            .push((kind.to_string(), note.to_string()));
    }

    fn durable(&self, _event: &pet_kernel::event::EventEnvelope) {}
}

fn unconfirmed_notes(store: &Store) -> Vec<String> {
    store
        .read_all_events(SESSION, BRANCH)
        .unwrap()
        .into_iter()
        .filter(|event| {
            event.category == Category::UserIntent
                && event.payload["applicationSource"]["machine"]["subtype"]
                    == "review-adjudication-unconfirmed"
        })
        .map(|event| note_text_of(store, &event))
        .collect()
}

fn unconfirmed_json(text: &str) -> serde_json::Value {
    assert!(text.contains("unconfirmed"), "{text}");
    let json = text.split_once('\n').map(|(_, json)| json).unwrap_or(text);
    serde_json::from_str(json).expect("unconfirmed record carries JSON")
}

fn adjudication_records(store: &Store) -> Vec<serde_json::Value> {
    store
        .read_all_events(SESSION, BRANCH)
        .unwrap()
        .into_iter()
        .filter(|event| {
            event.category == Category::UserIntent
                && event.payload["applicationSource"]["machine"]["subtype"] == "review-adjudication"
        })
        .map(|event| {
            let text = note_text_of(store, &event);
            let json = text.split_once('\n').map(|(_, json)| json).unwrap_or(&text);
            serde_json::from_str(json).expect("adjudication record carries JSON")
        })
        .collect()
}

#[tokio::test(flavor = "multi_thread")]
async fn long_structured_review_report_reaches_full_adjudication_and_durable_consumption_record() {
    let root = temp_root("review-long-report");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let tail = "TAIL_LONG_REPORT_MARKER_7a3e";
    let report: &'static str = Box::leak(long_real_shape_review_report(tail).into_boxed_str());
    assert!(report.chars().count() > 3_000);
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "hello"),
            text("draft"),
            text(
                r#"{"status":"continue","reason":"F1 confirmed","next_step":"fix F1: add the date","source":"review","findingIds":["F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"observed gap"},{"findingId":"F2","decision":"rejected","reason":"style only"}]}"#,
            ),
            write_call(&target, "hello dated"),
            text("final after rework"),
        ],
    ));
    let port = Arc::new(SequenceReview {
        outputs: Mutex::new(
            [
                report,
                r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
            ]
            .into_iter()
            .collect(),
        ),
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let turn_report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-long-report",
                "submission:review-long-report",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(turn_report.answer, "final after rework");
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "hello dated");
    assert_eq!(
        port.requests.lock().unwrap().len(),
        2,
        "one review per candidate; the long report adds no extra reviewer round"
    );
    assert_eq!(
        provider.request_count(),
        5,
        "the long report opens exactly one adjudication checkpoint round"
    );
    let requests = provider.requests.lock().unwrap();
    let adjudication_text = requests[2]
        .messages
        .iter()
        .map(|message| message.text.as_str())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        adjudication_text.contains("Automatic reviewer findings awaiting per-finding adjudication"),
        "the report reached the mandatory adjudication checkpoint"
    );
    assert!(
        adjudication_text.contains(tail),
        "the complete long report reached adjudication: tail missing"
    );
    drop(requests);

    let events = store.read_all_events(SESSION, BRANCH).unwrap();
    let review_note_event = events
        .iter()
        .find(|event| {
            event.category == Category::UserIntent
                && note_text_of(&store, event).contains("structured JSON (parsed)")
        })
        .expect("durable review note");
    let review_note = note_text_of(&store, review_note_event);
    assert!(
        review_note.contains(tail),
        "the durable review note keeps the whole long report"
    );
    assert!(!review_note.contains("[truncated at the"));
    assert!(
        review_note.contains("Review candidate:"),
        "the durable review note names the candidate it judged"
    );

    let adjudication_event = events
        .iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.payload["applicationSource"]["machine"]["subtype"] == "review-adjudication"
        })
        .expect("durable adjudication record");
    let adjudication_note = note_text_of(&store, adjudication_event);
    let record: serde_json::Value = serde_json::from_str(
        adjudication_note
            .split_once('\n')
            .map(|(_, json)| json)
            .unwrap_or(&adjudication_note),
    )
    .expect("adjudication record carries JSON");
    assert_eq!(record["schema"], "review-adjudication/1");
    assert_eq!(record["status"], "continue");
    assert_eq!(record["nextStep"], "fix F1: add the date");
    assert_eq!(record["source"], "review");
    assert_eq!(record["findingIds"], json!(["F1"]));
    assert_eq!(record["adjudications"][0]["findingId"], "F1");
    assert_eq!(record["adjudications"][0]["decision"], "confirmed");
    assert_eq!(record["adjudications"][0]["reason"], "observed gap");
    assert_eq!(record["adjudications"][1]["findingId"], "F2");
    assert_eq!(record["adjudications"][1]["decision"], "rejected");
    assert_eq!(record["adjudications"][1]["reason"], "style only");
    assert_eq!(
        record["adjudications"].as_array().unwrap().len(),
        2,
        "{record}"
    );
    assert!(
        review_note.contains("真实浏览器未验证"),
        "top-level unchecked text stays complete in the review note: {review_note}"
    );
    assert!(
        record["candidate"]["workspaceVersion"].as_u64().is_some(),
        "the adjudication record names the reviewed candidate: {record}"
    );
    assert!(
        record["reviewNoteOrdinal"].as_u64().is_some(),
        "the adjudication record names the review note it belongs to: {record}"
    );

    let edit_event = events
        .iter()
        .find(|event| {
            event.category == Category::ToolCall
                && event.sequence > adjudication_event.sequence
                && event.payload["toolName"] == "fs.write"
        })
        .expect("the confirmed finding's subsequent edit is durable after adjudication");
    assert!(edit_event.payload["target"]["normalizedTarget"]
        .as_str()
        .unwrap_or_default()
        .ends_with("note.txt"));
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn rejected_review_finding_records_durable_adjudication_without_extra_round() {
    let root = temp_root("review-rejected-record");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "hello"),
            text("draft"),
            text(
                r#"{"status":"done","reason":"note is complete","adjudications":[{"findingId":"F1","decision":"rejected","reason":"note.txt already carries the date"}]}"#,
            ),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the date is missing","evidence":"note.txt:1","nextCheck":"check note.txt"}],"unchecked":[],"nextCheck":["open note.txt"]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-rejected-record",
                "submission:review-rejected-record",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "draft");
    assert_eq!(provider.request_count(), 3);
    assert_eq!(port.requests.lock().unwrap().len(), 1);
    let events = store.read_all_events(SESSION, BRANCH).unwrap();
    let adjudication_event = events
        .iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.payload["applicationSource"]["machine"]["subtype"] == "review-adjudication"
        })
        .expect("rejected adjudication is durable");
    let note = note_text_of(&store, adjudication_event);
    let record: serde_json::Value =
        serde_json::from_str(note.split_once('\n').map(|(_, json)| json).unwrap_or(&note))
            .expect("adjudication record carries JSON");
    assert_eq!(record["status"], "done");
    assert_eq!(record["nextStep"], serde_json::Value::Null);
    assert_eq!(record["adjudications"][0]["findingId"], "F1");
    assert_eq!(record["adjudications"][0]["decision"], "rejected");
    assert_eq!(
        record["adjudications"][0]["reason"],
        "note.txt already carries the date"
    );
    assert_eq!(
        record["adjudications"].as_array().unwrap().len(),
        1,
        "{record}"
    );
    assert!(
        note_texts(&store)
            .iter()
            .any(|note| note.contains("open note.txt")),
        "top-level nextCheck text stays complete in the review note"
    );
    assert!(
        !events.iter().any(|event| {
            event.category == Category::UserIntent
                && event.payload["applicationSource"]["machine"]["subtype"] == "checkpoint"
        }),
        "a rejected report opens no rework step"
    );
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn malformed_review_report_stays_bounded_and_opens_no_adjudication() {
    let root = temp_root("review-malformed");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let malformed: &'static str = Box::leak(
        format!(
            r#"{{"verdict":"gaps","findings":[{{"id":"F1","kind":"observed","claim":"{}","evidence":"note.txt:1"}}"#,
            "未闭合".repeat(1500)
        )
        .into_boxed_str(),
    );
    assert!(malformed.chars().count() > 3_000);
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "hello"),
            text("draft"),
            text("final after unstructured note"),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: malformed,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-malformed",
                "submission:review-malformed",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "final after unstructured note");
    assert_eq!(provider.request_count(), 3);
    assert_eq!(port.requests.lock().unwrap().len(), 1);
    let events = store.read_all_events(SESSION, BRANCH).unwrap();
    assert!(
        !events.iter().any(|event| {
            event.category == Category::UserIntent
                && event.payload["applicationSource"]["machine"]["subtype"] == "review-adjudication"
        }),
        "malformed output is not adjudicated as structured findings"
    );
    let note = events
        .iter()
        .filter(|event| event.category == Category::UserIntent)
        .map(|event| note_text_of(&store, event))
        .find(|text| text.contains("could not be parsed"))
        .expect("unstructured review note");
    assert!(
        note.chars().count() <= 4_500,
        "malformed note is bounded: {}",
        note.chars().count()
    );
    assert!(note.contains("[truncated at the"));
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn invalid_adjudication_delivers_with_visible_unconfirmed_record_and_no_retry() {
    let report_f1 = r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the note is wrong","evidence":"note.txt:1","nextCheck":"fix note.txt"}],"unchecked":[],"nextCheck":[]}"#;
    let report_f1_f2 = r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the note is wrong","evidence":"note.txt:1","nextCheck":"fix note.txt"},{"id":"F2","kind":"observed","claim":"second gap","evidence":"note.txt:2","nextCheck":"fix second"}],"unchecked":[],"nextCheck":[]}"#;
    for (label, review_output, reply, detail_needle) in [
        (
            "missing-adjudications",
            report_f1,
            r#"{"status":"done","reason":"complete"}"#,
            "F1",
        ),
        (
            "partial-missing-adjudication",
            report_f1_f2,
            r#"{"status":"done","reason":"complete","adjudications":[{"findingId":"F1","decision":"rejected","reason":"checked"}]}"#,
            "F2",
        ),
        (
            "unparseable",
            report_f1,
            "not json at all",
            "actionable decision",
        ),
        (
            "done-with-confirmed-finding",
            report_f1,
            r#"{"status":"done","reason":"complete","adjudications":[{"findingId":"F1","decision":"confirmed","reason":"gap remains"}]}"#,
            "confirmed/needs_check",
        ),
    ] {
        let root = temp_root(&format!("review-invalid-nonfatal-{label}"));
        let workspace = root.join("workspace");
        let store =
            Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
        let target = workspace.join("note.txt");
        let provider = Arc::new(ReviewAware::new(
            vec![
                write_call(&target, "hello"),
                text("draft"),
                text("UNEXPECTED_REWORK_OR_RETRY_TURN"),
            ],
            reply,
        ));
        let port = Arc::new(StaticReview {
            output: review_output,
            requests: Mutex::new(Vec::new()),
        });
        let config = LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port),
            environment_tail: false,
            ..LoopConfig::default()
        };
        let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
        let display = Arc::new(RecordingDisplay::default());
        let mut turn_control = control();
        turn_control.display = display.clone();
        let report = runner
            .run_turn(
                request_for(
                    &store,
                    &format!("turn:review-invalid-{label}"),
                    &format!("submission:review-invalid-{label}"),
                    "write a dated note",
                ),
                turn_control,
            )
            .await
            .unwrap();
        assert_ne!(
            report.terminal_state,
            TerminalState::Failed,
            "{label}: invalid adjudication must not fail the turn: {:?}",
            report.reason_codes
        );
        assert_eq!(report.answer, "draft", "{label}: draft is preserved");
        assert_eq!(
            provider.request_count(),
            3,
            "{label}: one adjudication checkpoint and zero model re-asks or rework rounds"
        );
        assert_eq!(
            std::fs::read_to_string(&target).unwrap(),
            "hello",
            "{label}: invalid adjudication queues no rework edit"
        );
        let events = store.read_all_events(SESSION, BRANCH).unwrap();
        assert!(
            events
                .iter()
                .any(|event| event.category == Category::Delivery),
            "{label}: delivery is committed"
        );
        assert!(
            adjudication_records(&store).is_empty(),
            "{label}: invalid adjudication must never masquerade as a review-adjudication success record"
        );
        assert!(
            !events.iter().any(|event| {
                event.category == Category::UserIntent
                    && event.payload["applicationSource"]["machine"]["subtype"] == "checkpoint"
            }),
            "{label}: no rework checkpoint step is queued"
        );
        let unconfirmed = unconfirmed_notes(&store);
        assert_eq!(unconfirmed.len(), 1, "{label}: {unconfirmed:?}");
        let record = unconfirmed_json(&unconfirmed[0]);
        assert_eq!(record["status"], "unconfirmed", "{label}: {record}");
        assert_eq!(record["adjudications"], json!([]), "{label}: {record}");
        let outcome_detail = record["outcomeDetail"].as_str().unwrap_or_default();
        assert!(
            outcome_detail.contains(detail_needle),
            "{label}: unconfirmed record must name why ({detail_needle}): {record}"
        );
        assert!(
            record["findingIds"]
                .as_array()
                .is_some_and(|ids| ids.iter().any(|id| id == "F1")),
            "{label}: unconfirmed record lists the still-unconfirmed finding ids: {record}"
        );
        assert!(
            display
                .diagnostics
                .lock()
                .unwrap()
                .iter()
                .any(|(_, note)| { note.contains("unconfirmed") && note.contains(detail_needle) }),
            "{label}: a visible diagnostic naming the unconfirmed adjudication is emitted"
        );
        drop(store);
        drop(runner);
        let _ = std::fs::remove_dir_all(root);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn review_adjudication_parent_budget_exhausted_uses_budget_terminal() {
    let root = temp_root("review-adjudication-parent-budget");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let mut provider_impl = ReviewAware::new(
        vec![write_call(&target, "hello"), text("draft")],
        r#"{"status":"continue","reason":"F1 confirmed","next_step":"fix the note","source":"review","findingIds":["F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"observed gap"}]}"#,
    );
    provider_impl.fail_checkpoint_once(ProviderError::new(
        ProviderErrorClass::ParentBudgetExhausted,
        "shared task budget exhausted",
    ));
    let provider = Arc::new(provider_impl);
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the note is wrong","evidence":"note.txt:1","nextCheck":"fix note.txt"}],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-adjudication-parent-budget",
                "submission:review-adjudication-parent-budget",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "{:?}",
        report.reason_codes
    );
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "budget_parent_exhausted"),
        "{:?}",
        report.reason_codes
    );
    let events = store.read_all_events(SESSION, BRANCH).unwrap();
    let delivery = events
        .iter()
        .rfind(|event| event.category == Category::Delivery)
        .expect("budget refusal delivers the draft as a labelled draft");
    assert_eq!(delivery.payload["partial"], json!(true));
    assert!(
        delivery.payload["pendingItems"]
            .as_array()
            .unwrap()
            .iter()
            .any(|item| item.as_str().unwrap_or_default().contains("draft")),
        "{}",
        delivery.payload["pendingItems"]
    );
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn review_adjudication_record_normalizes_source_and_ids() {
    let root = temp_root("review-adjudication-normalize");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "hello"),
            text("draft"),
            text(
                r#"{"status":"continue","reason":"F1 confirmed","next_step":" fix it ","source":"Review","findingIds":[" F1 "," F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"observed gap"}]}"#,
            ),
            text("final after rework"),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the note is wrong","evidence":"note.txt:1","nextCheck":"fix note.txt"}],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-adjudication-normalize",
                "submission:review-adjudication-normalize",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "final after rework");
    let records = adjudication_records(&store);
    assert_eq!(records.len(), 1, "{records:?}");
    let record = &records[0];
    assert_eq!(record["status"], "continue", "{record}");
    assert_eq!(record["outcome"], "step_queued", "{record}");
    assert_eq!(record["source"], "review", "{record}");
    assert_eq!(record["findingIds"], json!(["F1"]), "{record}");
    assert_eq!(record["nextStep"], "fix it", "{record}");
    assert_eq!(record["proposed"]["source"], "review", "{record}");
    assert_eq!(record["proposed"]["findingIds"], json!(["F1"]), "{record}");
    assert_eq!(record["proposed"]["nextStep"], "fix it", "{record}");
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn done_adjudication_record_keeps_validated_required_check_ids() {
    let root = temp_root("review-adjudication-done-checks");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            plan_update_call(json!([
                {"id":"D1","requirement":"deliver the date line","required":true,"status":"addressed","evidence":"model checked note.txt"}
            ])),
            write_call(&target, "hello"),
            text("draft"),
            text(
                r#"{"status":"done","reason":"complete","checkIds":[" D1 "," D1"],"adjudications":[{"findingId":"F1","decision":"rejected","reason":"note.txt already carries the date"}]}"#,
            ),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the date is missing","evidence":"note.txt:1","nextCheck":"check note.txt"}],"unchecked":[],"nextCheck":["open note.txt"]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-adjudication-done-checks",
                "submission:review-adjudication-done-checks",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "draft");
    let records = adjudication_records(&store);
    assert_eq!(records.len(), 1, "{records:?}");
    let record = &records[0];
    assert_eq!(record["status"], "done", "{record}");
    assert_eq!(record["outcome"], "done", "{record}");
    assert_eq!(record["checkIds"], json!(["D1"]), "{record}");
    assert_eq!(record["proposed"]["checkIds"], json!(["D1"]), "{record}");
    assert_eq!(record["findingIds"], json!([]), "{record}");
    assert_eq!(
        record["adjudications"].as_array().unwrap().len(),
        1,
        "{record}"
    );
    assert_eq!(record["adjudications"][0]["findingId"], "F1", "{record}");
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn unchecked_and_next_check_only_report_never_opens_adjudication_or_blocks_delivery() {
    for (label, checkpoint_reply) in [
        (
            "if-asked-would-reject",
            r#"{"status":"done","reason":"items rejected","adjudications":[{"findingId":"U1","decision":"rejected","reason":"browser already checked"},{"findingId":"N1","decision":"rejected","reason":"rerun already recorded"}]}"#,
        ),
        (
            "if-asked-unadjudicated",
            r#"{"status":"done","reason":"complete"}"#,
        ),
    ] {
        let root = temp_root(&format!("review-u-n-only-{label}"));
        let workspace = root.join("workspace");
        let store =
            Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
        let target = workspace.join("note.txt");
        let provider = Arc::new(ReviewAware::new(
            vec![
                write_call(&target, "hello"),
                text("draft"),
                text("UNEXPECTED_EXTRA_ROUND"),
            ],
            checkpoint_reply,
        ));
        let port = Arc::new(StaticReview {
            output: r#"{"verdict":"unverified","findings":[],"unchecked":["真实浏览器未验证"],"nextCheck":["重跑探针并核对截图"]}"#,
            requests: Mutex::new(Vec::new()),
        });
        let config = LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port),
            environment_tail: false,
            ..LoopConfig::default()
        };
        let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
        let report = runner
            .run_turn(
                request_for(
                    &store,
                    &format!("turn:review-u-n-only-{label}"),
                    &format!("submission:review-u-n-only-{label}"),
                    "write a dated note",
                ),
                control(),
            )
            .await
            .unwrap();
        assert_ne!(report.terminal_state, TerminalState::Failed, "{label}");
        assert_eq!(report.answer, "draft", "{label}");
        assert_eq!(
            provider.request_count(),
            2,
            "{label}: U/N-only report must cost zero extra parent model requests"
        );
        let requests = provider.requests.lock().unwrap();
        assert!(
            !requests
                .iter()
                .any(|request| request.messages.iter().any(|message| message
                    .text
                    .contains("Automatic reviewer findings awaiting per-finding adjudication"))),
            "{label}: U/N-only report must not open an adjudication checkpoint"
        );
        drop(requests);
        let notes = note_texts(&store);
        assert!(
            !notes
                .iter()
                .any(|note| note.contains("A read-only reviewer returned")),
            "{label}: a structured U/N-only report Proceeds without a model round and writes no duplicate fish-review note: {notes:?}"
        );
        assert!(adjudication_records(&store).is_empty(), "{label}");
        assert!(unconfirmed_notes(&store).is_empty(), "{label}");
        drop(store);
        drop(runner);
        let _ = std::fs::remove_dir_all(root);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn rejected_findings_finish_done_while_unadjudicated_unchecked_and_next_check_stay_recorded()
{
    for (label, reply, expect_confirmed_record) in [
        (
            "f1-only-adjudicated",
            r#"{"status":"done","reason":"complete","adjudications":[{"findingId":"F1","decision":"rejected","reason":"note.txt already carries the date"}]}"#,
            true,
        ),
        (
            "stray-u1-adjudication",
            r#"{"status":"done","reason":"complete","adjudications":[{"findingId":"F1","decision":"rejected","reason":"note.txt already carries the date"},{"findingId":"U1","decision":"rejected","reason":"crank direction is outside the user goal"}]}"#,
            false,
        ),
    ] {
        let root = temp_root(&format!("review-rejected-next-{label}"));
        let workspace = root.join("workspace");
        let store =
            Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
        let target = workspace.join("note.txt");
        let provider = Arc::new(ReviewAware::new(
            vec![
                write_call(&target, "hello"),
                text("draft"),
                text("UNEXPECTED_EXTRA_ROUND"),
            ],
            reply,
        ));
        let port = Arc::new(StaticReview {
            output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the date is missing","evidence":"note.txt:1","nextCheck":"check note.txt"}],"unchecked":["曲柄方向"],"nextCheck":["open note.txt"]}"#,
            requests: Mutex::new(Vec::new()),
        });
        let config = LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port),
            environment_tail: false,
            ..LoopConfig::default()
        };
        let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
        let report = runner
            .run_turn(
                request_for(
                    &store,
                    &format!("turn:review-rejected-next-{label}"),
                    &format!("submission:review-rejected-next-{label}"),
                    "write a dated note",
                ),
                control(),
            )
            .await
            .unwrap();
        assert_ne!(report.terminal_state, TerminalState::Failed, "{label}");
        assert_eq!(report.answer, "draft", "{label}");
        assert_eq!(
            provider.request_count(),
            3,
            "{label}: no retry or rework round"
        );
        let events = store.read_all_events(SESSION, BRANCH).unwrap();
        assert!(
            events
                .iter()
                .any(|event| event.category == Category::Delivery),
            "{label}: candidate delivers"
        );
        assert!(
            !events.iter().any(|event| {
                event.category == Category::UserIntent
                    && event.payload["applicationSource"]["machine"]["subtype"] == "checkpoint"
            }),
            "{label}: no rework checkpoint step is queued"
        );
        let notes = note_texts(&store);
        assert!(
            notes
                .iter()
                .any(|note| note.contains("曲柄方向") && note.contains("open note.txt")),
            "{label}: unchecked and nextCheck stay complete in the fish-review note"
        );
        if expect_confirmed_record {
            let records = adjudication_records(&store);
            assert_eq!(records.len(), 1, "{label}: {records:?}");
            assert_eq!(records[0]["status"], "done", "{label}");
            let decisions = records[0]["adjudications"].as_array().unwrap();
            assert_eq!(decisions.len(), 1, "{label}: {records:?}");
            assert_eq!(decisions[0]["findingId"], "F1");
            assert_eq!(decisions[0]["decision"], "rejected");
            assert!(unconfirmed_notes(&store).is_empty(), "{label}");
        } else {
            assert!(
                adjudication_records(&store).is_empty(),
                "{label}: stray U1 adjudication is not accepted as a valid F* record"
            );
            let unconfirmed = unconfirmed_notes(&store);
            assert_eq!(unconfirmed.len(), 1, "{label}: {unconfirmed:?}");
            let record = unconfirmed_json(&unconfirmed[0]);
            assert_eq!(record["adjudications"], json!([]));
            assert!(
                record["outcomeDetail"]
                    .as_str()
                    .unwrap_or_default()
                    .contains("U1"),
                "{label}: unconfirmed record names unknown U1: {record}"
            );
        }
        drop(store);
        drop(runner);
        let _ = std::fs::remove_dir_all(root);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn confirmed_finding_with_blank_continue_next_step_is_unconfirmed_without_rework_or_failure()
{
    let root = temp_root("review-blank-next-step");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(ReviewAware::new(
        vec![
            write_call(&target, "hello"),
            text("draft"),
            text("UNEXPECTED_REWORK_TURN"),
        ],
        r#"{"status":"continue","reason":"F1 confirmed","next_step":"   ","source":"review","findingIds":["F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"observed gap"}]}"#,
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the note is wrong","evidence":"note.txt:1","nextCheck":"fix note.txt"}],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-blank-next-step",
                "submission:review-blank-next-step",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_ne!(
        report.terminal_state,
        TerminalState::Failed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "draft");
    assert_eq!(
        provider.request_count(),
        3,
        "no model re-ask and no rework round"
    );
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "hello");
    let events = store.read_all_events(SESSION, BRANCH).unwrap();
    assert!(events
        .iter()
        .any(|event| event.category == Category::Delivery));
    assert!(adjudication_records(&store).is_empty());
    assert!(
        !events.iter().any(|event| {
            event.category == Category::UserIntent
                && event.payload["applicationSource"]["machine"]["subtype"] == "checkpoint"
        }),
        "no rework step is queued from a blank next_step"
    );
    let unconfirmed = unconfirmed_notes(&store);
    assert_eq!(unconfirmed.len(), 1);
    let record = unconfirmed_json(&unconfirmed[0]);
    assert_eq!(record["status"], "unconfirmed");
    assert_eq!(record["adjudications"], json!([]));
    assert!(
        record["outcomeDetail"]
            .as_str()
            .unwrap_or_default()
            .contains("next_step"),
        "blank next_step reason is preserved in the unconfirmed record: {record}"
    );
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn reviewer_adjudication_with_blank_decision_reason_is_unconfirmed_without_rework_or_failure()
{
    for (label, reply) in [
        (
            "done",
            r#"{"status":"done","reason":"   ","adjudications":[{"findingId":"F1","decision":"rejected","reason":"not a gap"}]}"#,
        ),
        (
            "blocked",
            r#"{"status":"blocked","reason":"","adjudications":[{"findingId":"F1","decision":"rejected","reason":"not a gap"}]}"#,
        ),
        (
            "continue",
            r#"{"status":"continue","reason":"  ","next_step":"fix note.txt","source":"review","findingIds":["F1"],"adjudications":[{"findingId":"F1","decision":"confirmed","reason":"observed gap"}]}"#,
        ),
    ] {
        let root = temp_root(&format!("review-blank-reason-{label}"));
        let workspace = root.join("workspace");
        let store =
            Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
        let target = workspace.join("note.txt");
        let provider = Arc::new(ReviewAware::new(
            vec![
                write_call(&target, "hello"),
                text("draft"),
                text("UNEXPECTED_REWORK_TURN"),
            ],
            reply,
        ));
        let port = Arc::new(StaticReview {
            output: r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the note is wrong","evidence":"note.txt:1","nextCheck":"fix note.txt"}],"unchecked":[],"nextCheck":[]}"#,
            requests: Mutex::new(Vec::new()),
        });
        let config = LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port),
            environment_tail: false,
            ..LoopConfig::default()
        };
        let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
        let report = runner
            .run_turn(
                request_for(
                    &store,
                    &format!("turn:review-blank-reason-{label}"),
                    &format!("submission:review-blank-reason-{label}"),
                    "write a dated note",
                ),
                control(),
            )
            .await
            .unwrap();
        assert_ne!(
            report.terminal_state,
            TerminalState::Failed,
            "{label}: {:?}",
            report.reason_codes
        );
        assert_eq!(report.answer, "draft", "{label}");
        assert_eq!(
            provider.request_count(),
            3,
            "{label}: no retry and no rework round"
        );
        assert_eq!(std::fs::read_to_string(&target).unwrap(), "hello");
        let events = store.read_all_events(SESSION, BRANCH).unwrap();
        assert!(
            events
                .iter()
                .any(|event| event.category == Category::Delivery),
            "{label}: delivery is committed"
        );
        assert!(adjudication_records(&store).is_empty(), "{label}");
        assert!(
            !events.iter().any(|event| {
                event.category == Category::UserIntent
                    && event.payload["applicationSource"]["machine"]["subtype"] == "checkpoint"
            }),
            "{label}: no rework step is queued from a blank decision reason"
        );
        let unconfirmed = unconfirmed_notes(&store);
        assert_eq!(unconfirmed.len(), 1, "{label}: {unconfirmed:?}");
        let record = unconfirmed_json(&unconfirmed[0]);
        assert_eq!(record["status"], "unconfirmed");
        assert_eq!(record["adjudications"], json!([]));
        assert!(
            record["outcomeDetail"]
                .as_str()
                .unwrap_or_default()
                .contains("reason"),
            "{label}: blank reason validation detail is visible in unconfirmed record: {record}"
        );
        drop(store);
        drop(runner);
        let _ = std::fs::remove_dir_all(root);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn gaps_with_zero_findings_is_not_delivered_as_a_clean_structured_report() {
    let root = temp_root("review-gaps-empty");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "hello"),
            text("draft"),
            text("final after gaps report"),
        ],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"gaps","findings":[],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-gaps-empty",
                "submission:review-gaps-empty",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(
        report.answer, "final after gaps report",
        "a gaps report with no findings must not be delivered as a clean structured report"
    );
    assert_eq!(provider.request_count(), 3);
    assert!(adjudication_records(&store).is_empty());
    let events = store.read_all_events(SESSION, BRANCH).unwrap();
    let review_note = events
        .iter()
        .filter(|event| event.category == Category::UserIntent)
        .map(|event| note_text_of(&store, event))
        .find(|text| text.contains("A read-only reviewer returned"))
        .expect("review note");
    assert!(review_note.contains("could not be parsed"));
    assert!(!review_note.contains("structured JSON (parsed)"));
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[derive(Debug)]
struct CapturingReview {
    requests: Mutex<Vec<FishReviewRequest>>,
}

impl FishReviewPort for CapturingReview {
    fn review(&self, request: FishReviewRequest) -> BoxFut<'_, Result<Option<String>, String>> {
        self.requests.lock().unwrap().push(request);
        Box::pin(async {
            Ok(Some(
                r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#.to_string(),
            ))
        })
    }
}

/// End to end: exec.run replaced notes.md 42 -> 43, then fs.write wrote 44. The
/// reviewer must receive the first-known-change binding (old digest only, original
/// unavailable), never the intermediate 43 as a captured original; the host observation
/// and freshness facts travel with the request.
#[tokio::test(flavor = "multi_thread")]
async fn exec_run_then_write_keeps_the_original_unavailable_and_reports_host_facts() {
    let root = temp_root("host-baseline-exec");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("notes.md");
    std::fs::write(&target, "42").unwrap();
    let (program, args) = if cfg!(windows) {
        ("cmd", vec!["/c", "echo 43>notes.md"])
    } else {
        ("sh", vec!["-c", "echo 43 > notes.md"])
    };
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: json!({"program": program, "args": args}),
                }],
            ),
            write_call(&target, "44"),
            text("draft"),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    runner
        .run_turn(
            request_for(
                &store,
                "turn:host-baseline-exec",
                "submission:host-baseline-exec",
                "update notes.md",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1, "one automatic review request");
    let request = &calls[0];
    let baseline = request
        .original_baselines
        .iter()
        .find(|baseline| baseline.path.ends_with("notes.md"))
        .expect("notes.md keeps a baseline binding");
    assert_eq!(baseline.state, pet_loop::BaselineState::Unavailable);
    assert_eq!(
        baseline.digest.as_deref(),
        Some(pet_kernel::canonical::sha256_digest(b"42").as_str()),
        "only the pre-command digest is known"
    );
    assert!(
        baseline.content.is_empty(),
        "the command's 43 and the later 44 must not become original content"
    );
    assert!(baseline.in_place);
    assert_eq!(
        request.original_baselines_total,
        request.original_baselines.len()
    );
    assert_eq!(request.original_baselines_dropped, 0);
    assert_eq!(request.host_observations.len(), 1);
    assert_eq!(request.host_observations_total, 1);
    assert_eq!(request.host_observations_dropped, 0);
    assert!(
        request.workspace_changed_after_last_execution,
        "a write after the recorded exec makes the earlier execution stale"
    );
    assert!(request
        .delivery_paths
        .iter()
        .any(|path| path.ends_with("notes.md")));
    assert_eq!(
        request.changed_paths_total,
        request.changed_paths.len() + request.changed_paths_dropped
    );
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

struct MergeControl {
    target: PathBuf,
}

impl pet_tools::tasks::TaskControl for MergeControl {
    fn spawn(
        &self,
        _call: pet_tools::tasks::TaskSpawnCall,
    ) -> BoxFut<'_, Result<pet_tools::tasks::TaskSpawnReply, String>> {
        Box::pin(async { Err("not used".into()) })
    }
    fn merge_proposal(
        &self,
        _identity: &Identity,
        digest: &str,
    ) -> Result<pet_tools::task_merge::MergeProposal, String> {
        Ok(pet_tools::task_merge::MergeProposal {
            digest: digest.to_string(),
            paths: vec![display(&self.target)],
            conflicts: Vec::new(),
        })
    }
    fn recheck_merge(&self, _identity: &Identity, _digest: &str) -> Result<(), String> {
        Ok(())
    }
    fn commit_merge(
        &self,
        _identity: &Identity,
        _digest: &str,
    ) -> pet_kernel::ports::ToolExecution {
        std::fs::write(&self.target, "43").expect("merge write");
        let mut execution = pet_kernel::ports::ToolExecution::succeeded("merged", Vec::new());
        execution.side_effect_started = true;
        execution.details = Some(json!({
            "written": [display(&self.target)],
            "deleted": [],
        }));
        execution
    }
    fn list(&self, _parent_turn_id: &str) -> serde_json::Value {
        json!([])
    }
    fn read(&self, _task_id: &str) -> Result<serde_json::Value, String> {
        Err("not used".into())
    }
    fn cancel(&self, _task_id: &str) -> Result<serde_json::Value, String> {
        Err("not used".into())
    }
    fn finish(
        &self,
        _parent_turn_id: &str,
        _background: bool,
    ) -> BoxFut<'_, Result<serde_json::Value, String>> {
        Box::pin(async { Ok(json!({})) })
    }
}

/// A predictable merge target is captured before the merge writes it, so the later
/// direct write keeps the true pre-merge 42 as the captured original.
#[tokio::test(flavor = "multi_thread")]
async fn task_merge_captures_its_target_before_writing_and_a_later_write_keeps_that_original() {
    let root = temp_root("host-baseline-merge");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("notes.md");
    std::fs::write(&target, "42").unwrap();
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "task.merge".into(),
                    arguments: json!({"planDigest": pet_kernel::canonical::sha256_digest(b"merge-test")}),
                }],
            ),
            write_call(&target, "44"),
            text("draft"),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    let mut registry = pet_tools::registry(&workspace);
    pet_tools::tasks::register_tools(
        &mut registry,
        Arc::new(MergeControl {
            target: target.clone(),
        }),
    );
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        registry,
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:fish-reminder".to_string(),
            model_id: "model:fish-reminder".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:host-baseline-merge",
                "submission:host-baseline-merge",
                "merge notes.md",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1);
    let baseline = calls[0]
        .original_baselines
        .iter()
        .find(|baseline| baseline.path.ends_with("notes.md"))
        .expect("merge target baseline");
    assert_eq!(baseline.state, pet_loop::BaselineState::Captured);
    assert_eq!(baseline.content, b"42");
    assert_eq!(
        baseline.digest.as_deref(),
        Some(pet_kernel::canonical::sha256_digest(b"42").as_str())
    );
    assert!(baseline.in_place);
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn command_change_in_a_skipped_directory_then_direct_write_never_captures_the_intermediate() {
    let root = temp_root("skipped-command-baseline");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("target").join("notes.md");
    std::fs::create_dir_all(target.parent().expect("target dir")).unwrap();
    std::fs::write(&target, "42").unwrap();
    let (program, args) = if cfg!(windows) {
        ("cmd", vec!["/c", r"echo 43>target\notes.md"])
    } else {
        ("sh", vec!["-c", "echo 43 > target/notes.md"])
    };
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: json!({"program": program, "args": args}),
                }],
            ),
            write_call(&target, "44"),
            text("draft"),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:skipped-command-baseline",
                "submission:skipped-command-baseline",
                "update target/notes.md",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1, "one automatic review request");
    let baseline = calls[0]
        .original_baselines
        .iter()
        .find(|baseline| baseline.path.ends_with("target/notes.md"))
        .unwrap_or_else(|| {
            panic!(
                "the skipped-path direct write keeps a baseline entry: {:?}",
                calls[0].original_baselines
            )
        });
    assert_eq!(
        baseline.state,
        pet_loop::BaselineState::Unavailable,
        "the command's 43 must not become a captured original: {baseline:?}"
    );
    assert!(baseline.content.is_empty());
    assert!(baseline.digest.is_none());
    assert!(
        baseline.in_place,
        "unknown existence must not assert the new-file shape: {baseline:?}"
    );
    assert_eq!(
        std::fs::read_to_string(&target).expect("target").trim(),
        "44"
    );
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_tracked_skipped_deliverable_found_only_by_point_fingerprint_enters_delivery_paths() {
    let root = temp_root("tracked-only-delivery");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("target").join("index.html");
    std::fs::create_dir_all(target.parent().expect("target dir")).unwrap();
    std::fs::write(&target, "before").unwrap();
    let (program, args) = if cfg!(windows) {
        ("cmd", vec!["/c", r"echo after>target\index.html"])
    } else {
        ("sh", vec!["-c", "echo after > target/index.html"])
    };
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: json!({"program": program, "args": args}),
                }],
            ),
            text("draft"),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    let mut request = request_for(
        &store,
        "turn:tracked-only-delivery",
        "submission:tracked-only-delivery",
        "update the page",
    );
    request.verification = Some(pet_kernel::VerifySpec {
        mode: pet_kernel::VerifyMode::Command,
        command: if cfg!(windows) {
            vec!["cmd".into(), "/c".into(), "exit 0".into()]
        } else {
            vec!["sh".into(), "-c".into(), "true".into()]
        },
        cwd: workspace.clone(),
        expect_exit_code: 0,
        expect_file: Some(target.clone()),
        expect_digest: None,
        artifacts: Vec::new(),
    });
    runner.run_turn(request, control()).await.unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(
        calls.len(),
        1,
        "point-fingerprint change still triggers review"
    );
    let request = &calls[0];
    assert!(
        request.changed_paths_total >= 1,
        "the tracked path changed by fingerprint must be counted: {:?}",
        request.changed_paths
    );
    assert!(
        request
            .delivery_paths
            .iter()
            .any(|path| path.ends_with("target/index.html")),
        "a point-fingerprint-only change must reach the delivery probe candidates: {:?}",
        request.delivery_paths
    );
    assert!(
        request
            .changed_paths
            .iter()
            .any(|path| path.ends_with("target/index.html")),
        "the changed path is visible to the reviewer: {:?}",
        request.changed_paths
    );
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

struct RelativeWrittenMergeControl {
    target: PathBuf,
    written: String,
}

impl pet_tools::tasks::TaskControl for RelativeWrittenMergeControl {
    fn spawn(
        &self,
        _call: pet_tools::tasks::TaskSpawnCall,
    ) -> BoxFut<'_, Result<pet_tools::tasks::TaskSpawnReply, String>> {
        Box::pin(async { Err("not used".into()) })
    }
    fn merge_proposal(
        &self,
        _identity: &Identity,
        digest: &str,
    ) -> Result<pet_tools::task_merge::MergeProposal, String> {
        Ok(pet_tools::task_merge::MergeProposal {
            digest: digest.to_string(),
            paths: vec![display(&self.target)],
            conflicts: Vec::new(),
        })
    }
    fn recheck_merge(&self, _identity: &Identity, _digest: &str) -> Result<(), String> {
        Ok(())
    }
    fn commit_merge(
        &self,
        _identity: &Identity,
        _digest: &str,
    ) -> pet_kernel::ports::ToolExecution {
        std::fs::write(&self.target, "43").expect("merge write");
        let mut execution = pet_kernel::ports::ToolExecution::succeeded("merged", Vec::new());
        execution.side_effect_started = true;
        execution.details = Some(json!({
            "written": [self.written],
            "deleted": [],
        }));
        execution
    }
    fn list(&self, _parent_turn_id: &str) -> serde_json::Value {
        json!([])
    }
    fn read(&self, _task_id: &str) -> Result<serde_json::Value, String> {
        Err("not used".into())
    }
    fn cancel(&self, _task_id: &str) -> Result<serde_json::Value, String> {
        Err("not used".into())
    }
    fn finish(
        &self,
        _parent_turn_id: &str,
        _background: bool,
    ) -> BoxFut<'_, Result<serde_json::Value, String>> {
        Box::pin(async { Ok(json!({})) })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn merge_relative_and_absolute_written_paths_share_one_workspace_identity() {
    let root = temp_root("merge-relative-identity");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("sub").join("notes.md");
    std::fs::create_dir_all(target.parent().expect("sub dir")).unwrap();
    std::fs::write(&target, "42").unwrap();
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "task.merge".into(),
                    arguments: json!({"planDigest": pet_kernel::canonical::sha256_digest(b"merge-relative")}),
                }],
            ),
            text("draft"),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    let mut registry = pet_tools::registry(&workspace);
    pet_tools::tasks::register_tools(
        &mut registry,
        Arc::new(RelativeWrittenMergeControl {
            target: target.clone(),
            written: "sub/notes.md".into(),
        }),
    );
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        registry,
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:fish-reminder".to_string(),
            model_id: "model:fish-reminder".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:merge-relative-identity",
                "submission:merge-relative-identity",
                "merge sub/notes.md",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1);
    let request = &calls[0];
    let baselines: Vec<_> = request
        .original_baselines
        .iter()
        .filter(|baseline| baseline.path.ends_with("notes.md"))
        .collect();
    assert_eq!(
        baselines.len(),
        1,
        "relative and absolute written paths must not create two contradictory baselines: {baselines:?}"
    );
    assert_eq!(baselines[0].state, pet_loop::BaselineState::Captured);
    assert_eq!(baselines[0].content, b"42");
    assert!(baselines[0].in_place);
    assert_eq!(
        request.changed_paths_total, 1,
        "one file identity must be counted once: {:?}",
        request.changed_paths
    );
    assert_eq!(
        request.delivery_paths,
        vec![display(&target)],
        "delivery paths use the workspace absolute identity"
    );
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_read_only_exec_start_preview_does_not_claim_the_workspace_changed() {
    let root = temp_root("exec-start-freshness");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("notes.md");
    let (program, args) = if cfg!(windows) {
        ("cmd", vec!["/c", "exit 0"])
    } else {
        ("sh", vec!["-c", "true"])
    };
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&target, "draft body"),
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: json!({"program": program, "args": args}),
                }],
            ),
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 1,
                    tool_name: "exec.start".into(),
                    arguments: json!({"program": program, "args": args}),
                }],
            ),
            text("draft"),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:exec-start-freshness",
                "submission:exec-start-freshness",
                "write and preview",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1, "the settled turn is reviewed once");
    let request = &calls[0];
    assert_eq!(
        request.host_observations_total, 1,
        "only the real exec.run execution is a host execution fact"
    );
    assert!(
        !request.workspace_changed_after_last_execution,
        "a read-only exec.start preview with no scan is not an observed file change"
    );
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn delete_by_exec_then_direct_write_keeps_the_removed_first_original() {
    let root = temp_root("delete-then-write-baseline");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("notes.md");
    std::fs::write(&target, "42").unwrap();
    let (program, args) = if cfg!(windows) {
        ("cmd", vec!["/c", "del notes.md"])
    } else {
        ("sh", vec!["-c", "rm notes.md"])
    };
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: json!({"program": program, "args": args}),
                }],
            ),
            write_call(&target, "44"),
            text("draft"),
            text(r#"{"verification":null}"#),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:delete-then-write-baseline",
                "submission:delete-then-write-baseline",
                "replace notes.md",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1, "one automatic review request");
    let baseline = calls[0]
        .original_baselines
        .iter()
        .find(|baseline| baseline.path.ends_with("notes.md"))
        .unwrap_or_else(|| {
            panic!(
                "notes.md baseline missing: {:?}",
                calls[0].original_baselines
            )
        });
    assert_eq!(
        baseline.state,
        pet_loop::BaselineState::Unavailable,
        "the command deletion's first-known state stays first: {baseline:?}"
    );
    assert_eq!(
        baseline.digest.as_deref(),
        Some(pet_kernel::canonical::sha256_digest(b"42").as_str()),
        "the pre-deletion digest 42 must survive the later direct write's Missing evidence"
    );
    assert!(baseline.content.is_empty());
    assert!(baseline.in_place);
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_later_intermediate_digest_does_not_replace_the_first_unavailable_binding() {
    let root = temp_root("big-shrink-cross-operation");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("big.md");
    std::fs::write(&target, vec![b'x'; 17 * 1024 * 1024]).unwrap();
    let (program, args) = if cfg!(windows) {
        ("cmd", vec!["/c", "echo 43>big.md"])
    } else {
        ("sh", vec!["-c", "echo 43 > big.md"])
    };
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: json!({"program": program, "args": args}),
                }],
            ),
            write_call(&target, "44"),
            text("draft"),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:big-shrink-cross-operation",
                "submission:big-shrink-cross-operation",
                "shrink big.md",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1, "one automatic review request");
    let baseline = calls[0]
        .original_baselines
        .iter()
        .find(|baseline| baseline.path.ends_with("big.md"))
        .unwrap_or_else(|| panic!("big.md baseline missing: {:?}", calls[0].original_baselines));
    assert_eq!(baseline.state, pet_loop::BaselineState::Unavailable);
    assert_eq!(
        baseline.digest, None,
        "the later direct write's pre-change digest 43 is an intermediate draft, not the original: {baseline:?}"
    );
    assert!(baseline.content.is_empty());
    assert!(baseline.in_place);
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn an_unrelated_too_large_file_does_not_disable_capture_of_an_unchanged_normal_file() {
    let root = temp_root("unrelated-too-large");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    std::fs::write(workspace.join("movie.bin"), vec![0u8; 17 * 1024 * 1024]).unwrap();
    let target = workspace.join("notes.md");
    std::fs::write(&target, "42").unwrap();
    let (program, args) = if cfg!(windows) {
        ("cmd", vec!["/c", "exit 0"])
    } else {
        ("sh", vec!["-c", "true"])
    };
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: json!({"program": program, "args": args}),
                }],
            ),
            write_call(&target, "44"),
            text("draft"),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:unrelated-too-large",
                "submission:unrelated-too-large",
                "update notes.md",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1, "one automatic review request");
    let baseline = calls[0]
        .original_baselines
        .iter()
        .find(|baseline| baseline.path.ends_with("notes.md"))
        .expect("notes.md baseline entry");
    assert_eq!(
        baseline.state,
        pet_loop::BaselineState::Captured,
        "a covered, scanned-unchanged normal file keeps its normal pre-image capture: {baseline:?}"
    );
    assert_eq!(baseline.content, b"42");
    assert_eq!(
        baseline.digest.as_deref(),
        Some(pet_kernel::canonical::sha256_digest(b"42").as_str())
    );
    assert!(baseline.in_place);
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[cfg(windows)]
#[tokio::test(flavor = "multi_thread")]
async fn a_case_only_unchanged_rename_triggers_review_and_enters_delivery_paths() {
    let root = temp_root("case-only-delivery");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("site").join("Index.html");
    std::fs::create_dir_all(target.parent().expect("site dir")).unwrap();
    std::fs::write(&target, "page").unwrap();
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: json!({
                        "program": "cmd",
                        "args": [
                            "/c",
                            r"ren site\Index.html tmp-entry.html & ren site\tmp-entry.html index.html"
                        ],
                    }),
                }],
            ),
            text("draft"),
            text(r#"{"verification":null}"#),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:case-only-delivery",
                "submission:case-only-delivery",
                "lowercase the entry file name",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(
        calls.len(),
        1,
        "a case-only rename is a real delivery change and must trigger review"
    );
    let request = &calls[0];
    assert!(
        request
            .delivery_paths
            .iter()
            .any(|path| path.ends_with("site/index.html")),
        "the renamed exact-lowercase entry reaches the delivery probe: {:?}",
        request.delivery_paths
    );
    assert_eq!(
        request.changed_paths_total, 1,
        "{:?}",
        request.changed_paths
    );
    assert!(
        request
            .changed_paths
            .iter()
            .any(|path| path.ends_with("site/index.html")),
        "the reviewer sees the exact-lowercase entry: {:?}",
        request.changed_paths
    );
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

fn incomplete_removal_call() -> ToolCallDraft {
    if cfg!(windows) {
        ToolCallDraft {
            call_index: 0,
            tool_name: "exec.run".into(),
            arguments: json!({
                "program": "cmd",
                "args": ["/c", r"move /Y notes.md saved.md & move /Y movie.bin target\movie.bin"],
            }),
        }
    } else {
        ToolCallDraft {
            call_index: 0,
            tool_name: "exec.run".into(),
            arguments: json!({
                "program": "sh",
                "args": ["-c", "mv notes.md saved.md && mv movie.bin target/movie.bin"],
            }),
        }
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn incomplete_scan_removal_then_command_recreate_is_unavailable_not_missing() {
    let root = temp_root("incomplete-removal-command");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    std::fs::write(workspace.join("notes.md"), "42").unwrap();
    std::fs::write(workspace.join("movie.bin"), vec![0u8; 17 * 1024 * 1024]).unwrap();
    std::fs::create_dir_all(workspace.join("target")).unwrap();
    let (recreate_program, recreate_args) = if cfg!(windows) {
        ("cmd", vec!["/c", "echo 44>notes.md"])
    } else {
        ("sh", vec!["-c", "echo 44 > notes.md"])
    };
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(FinishReason::ToolUse, "", vec![incomplete_removal_call()]),
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 1,
                    tool_name: "exec.run".into(),
                    arguments: json!({"program": recreate_program, "args": recreate_args}),
                }],
            ),
            text("draft"),
            text(r#"{"verification":null}"#),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:incomplete-removal-command",
                "submission:incomplete-removal-command",
                "recreate notes.md",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1, "one automatic review request");
    let baseline = calls[0]
        .original_baselines
        .iter()
        .find(|baseline| baseline.path.ends_with("notes.md"))
        .unwrap_or_else(|| {
            panic!(
                "notes.md baseline missing: {:?}",
                calls[0].original_baselines
            )
        });
    assert_eq!(
        baseline.state,
        pet_loop::BaselineState::Unavailable,
        "a complete later scan's added entry cannot prove new after an earlier incomplete scan omitted removals: {baseline:?}"
    );
    assert!(baseline.in_place);
    assert!(baseline.digest.is_none());
    assert!(baseline.content.is_empty());
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn incomplete_scan_removal_then_direct_write_is_unavailable_not_missing() {
    let root = temp_root("incomplete-removal-direct");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    std::fs::write(workspace.join("notes.md"), "42").unwrap();
    std::fs::write(workspace.join("movie.bin"), vec![0u8; 17 * 1024 * 1024]).unwrap();
    std::fs::create_dir_all(workspace.join("target")).unwrap();
    let target = workspace.join("notes.md");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(FinishReason::ToolUse, "", vec![incomplete_removal_call()]),
            write_call(&target, "44"),
            text("draft"),
            text(r#"{"verification":null}"#),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:incomplete-removal-direct",
                "submission:incomplete-removal-direct",
                "recreate notes.md",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1, "one automatic review request");
    let baseline = calls[0]
        .original_baselines
        .iter()
        .find(|baseline| baseline.path.ends_with("notes.md"))
        .unwrap_or_else(|| {
            panic!(
                "notes.md baseline missing: {:?}",
                calls[0].original_baselines
            )
        });
    assert_eq!(
        baseline.state,
        pet_loop::BaselineState::Unavailable,
        "direct-write control must also stay unavailable after an incomplete-scan removal: {baseline:?}"
    );
    assert!(baseline.in_place);
    assert!(baseline.content.is_empty());
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn declared_new_file_created_by_exec_stays_missing_despite_unrelated_scan_refusal() {
    let root = temp_root("same-operation-declared-new");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    std::fs::write(workspace.join("movie.bin"), vec![0u8; 17 * 1024 * 1024]).unwrap();
    let declared = workspace.join("new.md");
    let (program, args) = if cfg!(windows) {
        ("cmd", vec!["/c", "echo 44>new.md"])
    } else {
        ("sh", vec!["-c", "echo 44 > new.md"])
    };
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: json!({"program": program, "args": args}),
                }],
            ),
            text("draft"),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    let mut request = request_for(
        &store,
        "turn:same-operation-declared-new",
        "submission:same-operation-declared-new",
        "create new.md",
    );
    request.verification = Some(pet_kernel::VerifySpec {
        mode: pet_kernel::VerifyMode::Command,
        command: if cfg!(windows) {
            vec!["cmd".into(), "/c".into(), "exit 0".into()]
        } else {
            vec!["sh".into(), "-c".into(), "true".into()]
        },
        cwd: workspace.clone(),
        expect_exit_code: 0,
        expect_file: Some(declared.clone()),
        expect_digest: None,
        artifacts: Vec::new(),
    });
    runner.run_turn(request, control()).await.unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1, "one automatic review request");
    let baseline = calls[0]
        .original_baselines
        .iter()
        .find(|baseline| baseline.path.ends_with("new.md"))
        .unwrap_or_else(|| panic!("new.md baseline missing: {:?}", calls[0].original_baselines));
    assert_eq!(
        baseline.state,
        pet_loop::BaselineState::Missing,
        "the declared path was point-read as absent before this operation; the unrelated refusal in the same scan must not erase that proof: {baseline:?}"
    );
    assert!(
        !baseline.in_place,
        "a proven new file keeps the new-file shape: {baseline:?}"
    );
    assert!(baseline.digest.is_none());
    assert!(baseline.content.is_empty());
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[cfg(windows)]
#[tokio::test(flavor = "multi_thread")]
async fn same_turn_write_then_case_only_rename_uses_latest_delivery_spelling() {
    let root = temp_root("same-turn-case-rename");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let upper = workspace.join("site").join("Index.html");
    let lower = workspace.join("site").join("index.html");
    std::fs::create_dir_all(upper.parent().expect("site dir")).unwrap();
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&upper, "page"),
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: json!({
                        "program": "cmd",
                        "args": [
                            "/c",
                            r"ren site\Index.html tmp-entry.html & ren site\tmp-entry.html index.html"
                        ],
                    }),
                }],
            ),
            text("draft"),
            text(r#"{"verification":null}"#),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:same-turn-case-rename",
                "submission:same-turn-case-rename",
                "write then lowercase the entry name",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(calls.len(), 1, "the rename triggers one review");
    let request = &calls[0];
    assert_eq!(
        request.delivery_paths,
        vec![display(&lower)],
        "delivery_paths keeps one identity with the latest spelling: {:?}",
        request.delivery_paths
    );
    assert_eq!(request.changed_paths_total, 1);
    assert_eq!(
        request.changed_paths,
        vec![display(&lower)],
        "display must not keep both case spellings: {:?}",
        request.changed_paths
    );
    let baseline = request
        .original_baselines
        .iter()
        .find(|baseline| baseline.path.ends_with("site/Index.html"))
        .unwrap_or_else(|| {
            panic!(
                "the first pre-image keeps its original spelling: {:?}",
                request.original_baselines
            )
        });
    assert_eq!(baseline.state, pet_loop::BaselineState::Missing);
    assert!(!baseline.in_place);
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[cfg(windows)]
#[tokio::test(flavor = "multi_thread")]
async fn same_turn_case_only_rename_updates_full_display_without_duplicate_spellings() {
    let root = temp_root("same-turn-case-rename-full");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let upper = workspace.join("site").join("Index.html");
    let lower = workspace.join("site").join("index.html");
    std::fs::create_dir_all(upper.parent().expect("site dir")).unwrap();
    let script = workspace.join("rename_fill.cmd");
    std::fs::write(
        &script,
        concat!(
            "@echo off\r\n",
            "ren site\\Index.html tmp-entry.html\r\n",
            "ren site\\tmp-entry.html index.html\r\n",
            "for /L %%i in (1,1,16) do echo x>extra%%i.txt\r\n",
        ),
    )
    .unwrap();
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![
            write_call(&upper, "page"),
            outcome(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: json!({
                        "program": "cmd",
                        "args": ["/c", pet_kernel::paths::native_path(&display(&script))],
                    }),
                }],
            ),
            text("draft"),
            text(r#"{"verification":null}"#),
        ],
    ));
    let port = Arc::new(CapturingReview {
        requests: Mutex::new(Vec::new()),
    });
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:same-turn-case-rename-full",
                "submission:same-turn-case-rename-full",
                "write, rename and create sixteen files",
            ),
            control(),
        )
        .await
        .unwrap();
    let calls = port.requests.lock().unwrap();
    assert_eq!(
        calls.len(),
        1,
        "the rename and additions trigger one review"
    );
    let request = &calls[0];
    assert_eq!(
        request.changed_paths_total, 17,
        "one entry identity plus sixteen new files: {:?}",
        request.changed_paths
    );
    assert_eq!(request.changed_paths.len(), 16);
    assert_eq!(request.changed_paths_dropped, 1);
    assert_eq!(
        request.changed_paths[0],
        display(&lower),
        "the first displayed identity is updated to the latest spelling: {:?}",
        request.changed_paths
    );
    assert!(
        !request
            .changed_paths
            .iter()
            .any(|path| path.ends_with("site/Index.html")),
        "old spelling must not remain in display: {:?}",
        request.changed_paths
    );
    assert_eq!(request.delivery_paths.len(), 17);
    assert_eq!(
        request.delivery_paths[0],
        display(&lower),
        "delivery_paths updates the existing identity in place: {:?}",
        request.delivery_paths
    );
    assert!(
        !request
            .delivery_paths
            .iter()
            .any(|path| path.ends_with("site/Index.html")),
        "old spelling must not remain in delivery_paths: {:?}",
        request.delivery_paths
    );
    let baseline = request
        .original_baselines
        .iter()
        .find(|baseline| baseline.path.ends_with("site/Index.html"))
        .unwrap_or_else(|| {
            panic!(
                "the first pre-image keeps its original spelling: {:?}",
                request.original_baselines
            )
        });
    assert_eq!(baseline.state, pet_loop::BaselineState::Missing);
    drop(calls);
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn reviewer_role_child_skips_propose_stop_checkpoint_but_other_children_keep_it() {
    for (label, backend, role_id, expected_checkpoints) in [
        ("reviewer-role-child", "backend:child", "reviewer", 0usize),
        ("ordinary-role-child", "backend:child", "planner", 1usize),
        ("roleless-child", "backend:child", "", 1usize),
        (
            "non-child-backend-with-reviewer-role",
            "backend:local-harness",
            "reviewer",
            1usize,
        ),
    ] {
        let root = temp_root(&format!("role-ckpt-{label}"));
        let workspace = root.join("workspace");
        let store =
            Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
        let provider = Arc::new(ReviewAware::new(
            vec![text("child report")],
            r#"{"status":"done","reason":"checked"}"#,
        ));
        let config = LoopConfig {
            fish_school_enabled: false,
            environment_tail: false,
            turn_checkpoints: true,
            role_id: role_id.to_string(),
            ..LoopConfig::default()
        };
        let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
        let report = runner
            .run_turn(
                request_for_backend(
                    &store,
                    &format!("turn:role-ckpt-{label}"),
                    &format!("submission:role-ckpt-{label}"),
                    "produce a report",
                    backend,
                ),
                control(),
            )
            .await
            .unwrap();
        assert_eq!(report.answer, "child report", "{label}");
        let requests = provider.requests.lock().unwrap();
        let checkpoint_count = requests
            .iter()
            .filter(|req| {
                req.messages
                    .iter()
                    .any(|m| m.text.contains("Act as the turn's stop checkpoint"))
            })
            .count();
        assert_eq!(
            checkpoint_count, expected_checkpoints,
            "{label}: ordinary stop-checkpoint count mismatch"
        );
        assert_eq!(
            requests.len(),
            1 + expected_checkpoints,
            "{label}: model requests must be work plus expected checkpoints only"
        );
        drop(requests);
        let pending = report.terminal_event.payload["pendingItems"]
            .as_array()
            .cloned()
            .unwrap_or_default();
        assert!(
            !pending.iter().any(|item| item
                .as_str()
                .is_some_and(|s| s.contains("the stop checkpoint could not decide"))),
            "{label}: no bogus stop-checkpoint pending item on clean report delivery: {pending:?}"
        );
        drop(store);
        drop(runner);
        let _ = std::fs::remove_dir_all(root);
    }
}

fn checkpoint_instruction_text(requests: &[pet_kernel::ports::ProviderRequest]) -> String {
    let checkpoint = requests
        .iter()
        .find(|req| {
            req.messages
                .iter()
                .any(|m| m.text.contains("Act as the turn's stop checkpoint"))
        })
        .expect("one stop checkpoint request was sent");
    checkpoint
        .messages
        .iter()
        .rev()
        .find(|m| m.text.contains("Act as the turn's stop checkpoint"))
        .expect("checkpoint instruction message")
        .text
        .clone()
}

#[tokio::test(flavor = "multi_thread")]
async fn stop_checkpoint_prompt_only_advertises_sources_present_in_context() {
    let root = temp_root("ckpt-routing-none");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let provider = Arc::new(ReviewAware::new(
        vec![text("draft")],
        r#"{"status":"done","reason":"done"}"#,
    ));
    let config = LoopConfig {
        fish_school_enabled: false,
        environment_tail: false,
        turn_checkpoints: true,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    runner
        .run_turn(
            request_for(
                &store,
                "turn:ckpt-routing-none",
                "submission:ckpt-routing-none",
                "answer the question",
            ),
            control(),
        )
        .await
        .unwrap();
    {
        let requests = provider.requests.lock().unwrap();
        let instruction = checkpoint_instruction_text(&requests);
        assert!(instruction.contains("\"source\":\"user\""), "{instruction}");
        assert!(
            !instruction.contains("\"source\":\"review\""),
            "no pending review report must not advertise review source: {instruction}"
        );
        assert!(
            !instruction.contains("\"source\":\"check\""),
            "no delivery checks must not advertise check source: {instruction}"
        );
    }
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);

    let root = temp_root("ckpt-routing-check-only");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let provider = Arc::new(ReviewAware::new(
        vec![
            plan_update_call(json!([
                {"id":"D1","requirement":"deliver the date line","required":true,"status":"pending"}
            ])),
            text("draft"),
        ],
        r#"{"status":"done","reason":"done"}"#,
    ));
    let runner = configured_runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        LoopConfig {
            fish_school_enabled: false,
            environment_tail: false,
            turn_checkpoints: true,
            ..LoopConfig::default()
        },
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:ckpt-routing-check-only",
                "submission:ckpt-routing-check-only",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    {
        let requests = provider.requests.lock().unwrap();
        let instruction = checkpoint_instruction_text(&requests);
        assert!(instruction.contains("\"source\":\"user\""), "{instruction}");
        assert!(
            instruction.contains("\"source\":\"check\""),
            "{instruction}"
        );
        assert!(
            !instruction.contains("\"source\":\"review\""),
            "plan checks without pending review must not advertise review source: {instruction}"
        );
    }
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[derive(Debug)]
struct SequencedReview {
    outputs: Mutex<std::collections::VecDeque<&'static str>>,
    requests: Mutex<Vec<FishReviewRequest>>,
}

impl FishReviewPort for SequencedReview {
    fn review(&self, request: FishReviewRequest) -> BoxFut<'_, Result<Option<String>, String>> {
        self.requests.lock().unwrap().push(request);
        let next = self
            .outputs
            .lock()
            .unwrap()
            .pop_front()
            .unwrap_or(r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#);
        Box::pin(async move { Ok(Some(next.to_string())) })
    }
}

const REVIEW_F1_GAPS: &str = r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","claim":"the note misses the date","evidence":"note.txt:1","nextCheck":"add the date"}],"unchecked":[],"nextCheck":[]}"#;

#[tokio::test(flavor = "multi_thread")]
async fn review_adjudication_omitted_finding_ids_queues_rework_once_without_retry() {
    let root = temp_root("adjudicate-derive-fids");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(ReviewAware::new(
        vec![
            write_call(&target, "draft v1"),
            text("draft answer"),
            write_call(&target, "fixed v2"),
            text("fixed answer"),
        ],
        r#"{"status":"continue","source":"review","reason":"F1 confirmed","next_step":"add the missing date to note.txt","adjudications":[{"findingId":"F1","decision":"confirmed","reason":"date absent from draft"}]}"#,
    ));
    let port = Arc::new(SequencedReview {
        outputs: Mutex::new([REVIEW_F1_GAPS].into_iter().collect()),
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        turn_checkpoints: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:adjudicate-derive-fids",
                "submission:adjudicate-derive-fids",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(
        report.answer, "fixed answer",
        "omitted findingIds with a complete confirmed adjudication must queue rework"
    );
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "fixed v2");
    assert_eq!(
        provider.request_count(),
        5,
        "4 work requests + exactly 1 adjudication checkpoint (zero retry requests)"
    );
    {
        let requests = provider.requests.lock().unwrap();
        let checkpoint_requests = requests
            .iter()
            .filter(|req| {
                req.messages
                    .iter()
                    .any(|m| m.text.contains("Act as the turn's stop checkpoint"))
            })
            .count();
        assert_eq!(
            checkpoint_requests, 1,
            "no re-ask of an already valid adjudication"
        );
    }
    let notes = note_texts(&store);
    assert!(
        notes.iter().any(|n| {
            n.contains("Review adjudication record")
                && n.contains("\"outcome\":\"step_queued\"")
                && n.contains("\"findingIds\":[\"F1\"]")
        }),
        "durable adjudication record carries derived findingIds: {notes:?}"
    );
    assert!(
        !notes
            .iter()
            .any(|n| n.contains("\"schema\":\"review-adjudication-unconfirmed/1\"")),
        "valid derived adjudication must not write an unconfirmed record: {notes:?}"
    );
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn review_adjudication_all_rejected_without_finding_ids_never_reworks() {
    let root = temp_root("adjudicate-all-rejected");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(ReviewAware::new(
        vec![
            write_call(&target, "draft v1"),
            text("draft answer"),
            text("UNEXPECTED_REWORK_AFTER_ALL_REJECTED"),
        ],
        r#"{"status":"continue","source":"review","reason":"F1 rejected","next_step":"none","adjudications":[{"findingId":"F1","decision":"rejected","reason":"claim is unsupported"}]}"#,
    ));
    let port = Arc::new(SequencedReview {
        outputs: Mutex::new([REVIEW_F1_GAPS].into_iter().collect()),
        requests: Mutex::new(Vec::new()),
    });
    let config = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port.clone()),
        environment_tail: false,
        turn_checkpoints: false,
        ..LoopConfig::default()
    };
    let runner = configured_runner(store.clone(), provider.clone(), &workspace, &root, config);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:adjudicate-all-rejected",
                "submission:adjudicate-all-rejected",
                "write a dated note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "draft answer");
    assert_eq!(std::fs::read_to_string(&target).unwrap(), "draft v1");
    assert_eq!(
        provider.request_count(),
        3,
        "2 work + 1 checkpoint, zero rework and zero retry requests"
    );
    assert_eq!(port.requests.lock().unwrap().len(), 1);
    let notes = note_texts(&store);
    assert!(notes
        .iter()
        .any(|n| n.contains("\"schema\":\"review-adjudication-unconfirmed/1\"")));
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn cli_headless_plain_prompt_is_original_but_wrapped_or_non_user_inputs_are_not() {
    for (label, source_kind, host_system, intent_kind, machine_source, expected_original) in [
        (
            "cli-plain",
            Some(pet_kernel::SourceKind::Cli),
            None,
            pet_kernel::IntentKind::UserMessage,
            false,
            true,
        ),
        (
            "headless-plain",
            Some(pet_kernel::SourceKind::Headless),
            None,
            pet_kernel::IntentKind::UserMessage,
            false,
            true,
        ),
        (
            "cli-legacy-flat-host-context",
            Some(pet_kernel::SourceKind::Cli),
            None,
            pet_kernel::IntentKind::UserMessage,
            false,
            false,
        ),
        (
            "headless-legacy-flat-host-context",
            Some(pet_kernel::SourceKind::Headless),
            None,
            pet_kernel::IntentKind::UserMessage,
            false,
            false,
        ),
        (
            "ui-plain-without-userTextRef",
            Some(pet_kernel::SourceKind::Ui),
            None,
            pet_kernel::IntentKind::UserMessage,
            false,
            false,
        ),
        (
            "ui-goal-continuation-shaped",
            Some(pet_kernel::SourceKind::Ui),
            None,
            pet_kernel::IntentKind::UserMessage,
            false,
            false,
        ),
        (
            "cli-host-system-layer",
            Some(pet_kernel::SourceKind::Cli),
            Some("host standing rules"),
            pet_kernel::IntentKind::UserMessage,
            false,
            true,
        ),
        (
            "headless-host-system-layer",
            Some(pet_kernel::SourceKind::Headless),
            Some("host standing rules"),
            pet_kernel::IntentKind::UserMessage,
            false,
            true,
        ),
        (
            "cli-host-history-wrapped-content",
            Some(pet_kernel::SourceKind::Cli),
            None,
            pet_kernel::IntentKind::UserMessage,
            false,
            false,
        ),
        (
            "cli-machine-application-source",
            Some(pet_kernel::SourceKind::Cli),
            None,
            pet_kernel::IntentKind::UserMessage,
            true,
            false,
        ),
    ] {
        let root = temp_root(&format!("origin-scope-{label}"));
        let workspace = root.join("workspace");
        let store =
            Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
        let target = workspace.join("note.txt");
        let provider = Arc::new(Scripted::new(
            ModelLimits::declared(131_072, 4_096).unwrap(),
            vec![write_call(&target, "hello"), text("draft")],
        ));
        let port = Arc::new(StaticReview {
            output: r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
            requests: Mutex::new(Vec::new()),
        });
        let config = LoopConfig {
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            ..LoopConfig::default()
        };
        let runner = configured_runner(store.clone(), provider, &workspace, &root, config);
        let prompt = if label == "cli-host-history-wrapped-content" {
            format!(
                "{}previous turn text{}{}",
                pet_context::HOST_BACKGROUND,
                pet_context::HOST_REQUEST,
                "把 notes.md 整理成会议纪要"
            )
        } else if label == "cli-legacy-flat-host-context"
            || label == "headless-legacy-flat-host-context"
        {
            let legacy = format!(
                "【助手上下文】\n\nhost system rules\n\n【对话历史】\n\n[user] 上一轮问题\n\n【本轮请求】\n\n{}",
                "把 notes.md 整理成会议纪要"
            );
            assert!(legacy.starts_with("【助手上下文】"));
            assert!(!legacy.contains(pet_context::HOST_BACKGROUND));
            assert!(!legacy.contains(pet_context::HOST_REQUEST));
            legacy
        } else {
            "把 notes.md 整理成会议纪要".to_string()
        };
        let mut request = request_for(
            &store,
            &format!("turn:origin-{label}"),
            &format!("submission:origin-{label}"),
            &prompt,
        );
        request.source_kind = source_kind;
        request.host_system = host_system.map(str::to_string);
        request.intent_kind = intent_kind;
        let app_source =
            machine_source.then(|| (json!({"machine":{"subtype":"fish-review"}}), prompt.clone()));
        runner
            .run_turn_with_source(request, control(), None, app_source)
            .await
            .unwrap();
        let calls = port.requests.lock().unwrap();
        assert_eq!(
            calls.len(),
            1,
            "{label}: reviewer port should be called once"
        );
        assert_eq!(
            calls[0].user_intent_is_original, expected_original,
            "{label}: user_intent_is_original mismatch"
        );
        if expected_original {
            assert_eq!(calls[0].user_intent, prompt, "{label}: user_intent text");
        }
        drop(calls);
        drop(store);
        drop(runner);
        let _ = std::fs::remove_dir_all(root);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn cli_earlier_turn_submission_is_not_relabelled_original_for_later_turn() {
    let root = temp_root("origin-two-turns");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let provider1 = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![text("answer one")],
    ));
    let config1 = LoopConfig {
        fish_school_enabled: false,
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner1 = configured_runner(store.clone(), provider1, &workspace, &root, config1);
    let mut req1 = request_for(
        &store,
        "turn:origin-t1",
        "submission:origin-t1",
        "first turn prompt",
    );
    req1.source_kind = Some(pet_kernel::SourceKind::Cli);
    runner1.run_turn(req1, control()).await.unwrap();
    drop(runner1);

    let target = workspace.join("note.txt");
    let provider2 = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![write_call(&target, "hello"), text("answer two")],
    ));
    let port2 = Arc::new(StaticReview {
        output: r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let config2 = LoopConfig {
        fish_school_enabled: true,
        fish_review: Some(port2.clone()),
        environment_tail: false,
        ..LoopConfig::default()
    };
    let runner2 = configured_runner(store.clone(), provider2, &workspace, &root, config2);
    let mut req2 = request_for(
        &store,
        "turn:origin-t2",
        "submission:origin-t2",
        "second turn prompt",
    );
    req2.source_kind = Some(pet_kernel::SourceKind::Cli);
    runner2.run_turn(req2, control()).await.unwrap();
    let calls = port2.requests.lock().unwrap();
    assert_eq!(calls.len(), 1);
    assert_eq!(calls[0].user_intent, "first turn prompt");
    assert!(
        !calls[0].user_intent_is_original,
        "another submission's contentRef in branch history is not this turn's verified original_user_text"
    );
    drop(calls);
    drop(store);
    drop(runner2);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn child_scope_roots_proceed_even_with_model_task_spawn_delegation() {
    let root = temp_root("review-child-scope");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).unwrap(),
        vec![write_call(&target, "hello"), text("draft")],
    ));
    let port = Arc::new(StaticReview {
        output: r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#,
        requests: Mutex::new(Vec::new()),
    });
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")))
        .with_child_scope_roots(vec![display(&workspace.join("scoped"))]);
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:fish-reminder".to_string(),
            model_id: "model:fish-reminder".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            fish_school_enabled: true,
            fish_review: Some(port.clone()),
            environment_tail: false,
            turn_checkpoints: false,
            ..LoopConfig::default()
        },
    );
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:review-child-scope",
                "submission:review-child-scope",
                "write a note",
            ),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.answer, "draft", "{:?}", report.reason_codes);
    assert!(port.requests.lock().unwrap().is_empty());
    assert!(store
        .task_children("turn:review-child-scope")
        .unwrap()
        .iter()
        .any(|child| child.origin.as_deref() == Some("model_task_spawn")));
    drop(store);
    drop(runner);
    let _ = std::fs::remove_dir_all(root);
}
