use pet_kernel::ports::{
    ChatMessage, FinishReason, Provider, ProviderErrorClass, ProviderRequest, ProviderSink,
    RecordingSink, Role, Usage,
};
use pet_kernel::CancelToken;
use pet_providers::provider_replay::{
    FixtureCodec, ReplayAttempt, ReplayClock, ReplayFault, ReplayFinish, ReplayFixture,
    ReplayFixtureError, ReplayProvider, ReplayRequestMatch, ReplayRequestRecord, ReplayResponse,
    REPLAY_FIXTURE_MULTI_REQUEST_VERSION, REPLAY_FIXTURE_VERSION,
};
use pet_providers::transport::RetryWaiter;
use std::sync::atomic::{AtomicUsize, Ordering};

fn request() -> ProviderRequest {
    ProviderRequest {
        request_id: "id-one".into(),
        provider_id: "fixture-provider".into(),
        model_id: "model".into(),
        messages: vec![ChatMessage::new(Role::User, "hello")],
        tools: vec![],
        max_tokens: 64,
        reasoning_enabled: false,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

fn fixture(request: &ProviderRequest, protocol: &str) -> ReplayFixture {
    ReplayFixture {
        format_version: REPLAY_FIXTURE_VERSION,
        fixture_id: "test-fixture".into(),
        provider_protocol: protocol.into(),
        request_match: Some(ReplayRequestMatch {
            canonical_digest: ReplayFixture::request_digest(request).unwrap(),
        }),
        responses: vec![
            ReplayResponse::Text {
                delta: "hel".into(),
            },
            ReplayResponse::Text { delta: "lo".into() },
            ReplayResponse::Complete {
                finish_reason: ReplayFinish::Stop,
                pruned_tool_calls: None,
            },
        ],
        usage: vec![Usage::reported(9, 2)],
        faults: vec![],
        clock: ReplayClock::default(),
        retry_responses: vec![],
        provider_id: "fixture-provider".into(),
        model_id: "model".into(),
        limits: None,
        capabilities: None,
        normalizations: vec![],
        exchanges: vec![],
        requests: vec![],
    }
}

#[tokio::test]
async fn retry_waiter_can_advance_virtual_time_without_wall_clock_delay() {
    let waited_ms = std::sync::Arc::new(AtomicUsize::new(0));
    let counted = std::sync::Arc::clone(&waited_ms);
    let waiter = RetryWaiter::new(move |duration| {
        let counted = std::sync::Arc::clone(&counted);
        Box::pin(async move {
            counted.fetch_add(duration.as_millis() as usize, Ordering::SeqCst);
        })
    });
    waiter.wait(std::time::Duration::from_millis(250)).await;
    assert_eq!(waited_ms.load(Ordering::SeqCst), 250);
}

#[tokio::test]
async fn same_request_replays_the_same_stream_and_usage() {
    let ask = request();
    let provider = ReplayProvider::new(fixture(&ask, "openai_chat"));
    let mut first = RecordingSink::default();
    let first_outcome = provider
        .stream(ask.clone(), &mut first, CancelToken::new())
        .await
        .unwrap();
    assert_eq!(first.text, "hello");
    assert_eq!(first_outcome.usage, Usage::reported(9, 2));

    let mut changed_id = ask.clone();
    changed_id.request_id = "another-id".into();
    let second_provider = ReplayProvider::new(fixture(&changed_id, "openai_chat"));
    let mut second = RecordingSink::default();
    let second_outcome = second_provider
        .stream(changed_id, &mut second, CancelToken::new())
        .await
        .unwrap();
    assert_eq!(second.text, first.text);
    assert_eq!(second_outcome.usage, first_outcome.usage);
    assert_eq!(first_outcome.finish_reason, FinishReason::Stop);
}

#[tokio::test]
async fn tool_calls_preserve_fixture_order() {
    let ask = request();
    let mut recorded = fixture(&ask, "anthropic_messages");
    recorded.responses = vec![
        ReplayResponse::ToolCall {
            name: "first".into(),
            arguments: serde_json::json!({"n": 1}),
        },
        ReplayResponse::ToolCall {
            name: "second".into(),
            arguments: serde_json::json!({"n": 2}),
        },
        ReplayResponse::Complete {
            finish_reason: ReplayFinish::ToolUse,
            pruned_tool_calls: None,
        },
    ];
    let provider = ReplayProvider::new(recorded);
    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(ask, &mut sink, CancelToken::new())
        .await
        .unwrap();
    assert_eq!(outcome.finish_reason, FinishReason::ToolUse);
    assert_eq!(
        sink.tool_calls
            .iter()
            .map(|call| call.tool_name.as_str())
            .collect::<Vec<_>>(),
        ["first", "second"]
    );
}

#[tokio::test]
async fn rate_limit_advances_only_the_fixture_clock() {
    let ask = request();
    let mut recorded = fixture(&ask, "gemini_generate_content");
    recorded.faults = vec![];
    recorded.retry_responses = vec![
        ReplayAttempt {
            responses: vec![],
            usage: None,
            fault: Some(ReplayFault {
                status: 429,
                retry_after_ms: Some(1_500),
                message: "slow down".into(),
            }),
        },
        ReplayAttempt {
            responses: vec![
                ReplayResponse::Text { delta: "ok".into() },
                ReplayResponse::Complete {
                    finish_reason: ReplayFinish::Stop,
                    pruned_tool_calls: None,
                },
            ],
            usage: Some(Usage::reported(3, 1)),
            fault: None,
        },
    ];
    recorded.clock.now_ms = 40;
    let provider = ReplayProvider::new(recorded);
    let mut sink = RecordingSink::default();
    let error = provider
        .stream(ask.clone(), &mut sink, CancelToken::new())
        .await
        .unwrap_err();
    assert_eq!(error.class, ProviderErrorClass::RateLimited);
    assert_eq!(provider.now_ms(), 1_540);
    let outcome = provider
        .stream(ask, &mut sink, CancelToken::new())
        .await
        .unwrap();
    assert_eq!(outcome.text, "ok");
    assert_eq!(provider.now_ms(), 1_540);
}

#[tokio::test]
async fn fixture_miss_is_a_typed_provider_error() {
    let ask = request();
    let provider = ReplayProvider::new(fixture(&ask, "responses"));
    let mut unseen = ask;
    unseen.messages[0].text = "unseen".into();
    let mut sink = RecordingSink::default();
    let error = provider
        .stream(unseen, &mut sink, CancelToken::new())
        .await
        .unwrap_err();
    assert_eq!(error.class, ProviderErrorClass::Internal);
    assert!(error.message.starts_with("fixture_miss:"));
}

fn attempt(text: &str, usage: Usage) -> ReplayAttempt {
    ReplayAttempt {
        responses: vec![
            ReplayResponse::Text { delta: text.into() },
            ReplayResponse::Complete {
                finish_reason: ReplayFinish::Stop,
                pruned_tool_calls: None,
            },
        ],
        usage: Some(usage),
        fault: None,
    }
}

/// A version-3 fixture for two requests, in the order they are given.
fn multi_request_fixture(first: &ProviderRequest, second: &ProviderRequest) -> ReplayFixture {
    ReplayFixture {
        format_version: REPLAY_FIXTURE_MULTI_REQUEST_VERSION,
        fixture_id: "two-requests".into(),
        provider_protocol: "scripted".into(),
        request_match: None,
        responses: vec![],
        usage: vec![],
        faults: vec![],
        clock: ReplayClock::default(),
        retry_responses: vec![],
        provider_id: "fixture-provider".into(),
        model_id: "model".into(),
        limits: None,
        capabilities: None,
        normalizations: vec![],
        exchanges: vec![],
        requests: vec![
            ReplayRequestRecord {
                request_match: ReplayRequestMatch {
                    canonical_digest: ReplayFixture::request_digest(first).expect("digest"),
                },
                attempts: vec![attempt("one", Usage::reported(3, 1))],
            },
            ReplayRequestRecord {
                request_match: ReplayRequestMatch {
                    canonical_digest: ReplayFixture::request_digest(second).expect("digest"),
                },
                attempts: vec![attempt("two", Usage::reported(5, 2))],
            },
        ],
    }
}

#[tokio::test]
async fn a_multi_request_fixture_answers_in_order_and_refuses_reordering() {
    let first = request();
    let mut second = request();
    second
        .messages
        .push(ChatMessage::new(Role::Assistant, "after the tool"));
    let provider = ReplayProvider::new(multi_request_fixture(&first, &second));
    assert_eq!(provider.recorded_requests(), 2);

    // Request 2 first: refused, and the position does not move.
    let mut sink = RecordingSink::default();
    let error = provider
        .stream(second.clone(), &mut sink, CancelToken::new())
        .await
        .unwrap_err();
    assert!(
        error.message.starts_with("fixture_miss:"),
        "{}",
        error.message
    );
    assert!(
        error.message.contains("recorded request 2 (1-based)")
            && error.message.contains("request 1 is next"),
        "{}",
        error.message
    );

    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(first.clone(), &mut sink, CancelToken::new())
        .await
        .expect("request 1 answers");
    assert_eq!(outcome.text, "one");
    assert_eq!(outcome.usage, Usage::reported(3, 1));

    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(second.clone(), &mut sink, CancelToken::new())
        .await
        .expect("request 2 answers");
    assert_eq!(outcome.text, "two");
    assert_eq!(outcome.usage, Usage::reported(5, 2));

    // Request 1 again would be the first answer standing in for the second request.
    let mut sink = RecordingSink::default();
    let error = provider
        .stream(first, &mut sink, CancelToken::new())
        .await
        .unwrap_err();
    assert!(
        error.message.starts_with("fixture_miss:")
            && error.message.contains("already served or passed"),
        "{}",
        error.message
    );
}

#[tokio::test]
async fn a_retry_is_an_attempt_of_its_own_request_and_not_of_the_next_one() {
    let first = request();
    let mut second = request();
    second
        .messages
        .push(ChatMessage::new(Role::Assistant, "after the tool"));
    let mut recorded = multi_request_fixture(&first, &second);
    recorded.requests[0].attempts = vec![
        ReplayAttempt {
            responses: vec![],
            usage: None,
            fault: Some(ReplayFault {
                status: 429,
                retry_after_ms: Some(500),
                message: "slow down".into(),
            }),
        },
        attempt("one after the retry", Usage::reported(3, 1)),
    ];
    let provider = ReplayProvider::new(recorded);

    let mut sink = RecordingSink::default();
    let error = provider
        .stream(first.clone(), &mut sink, CancelToken::new())
        .await
        .unwrap_err();
    assert_eq!(error.class, ProviderErrorClass::RateLimited);
    assert!(
        provider.retry_available(),
        "request 1 has a recorded retry behind the 429"
    );
    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(first.clone(), &mut sink, CancelToken::new())
        .await
        .expect("the retry answers");
    assert_eq!(outcome.text, "one after the retry");
    assert!(
        !provider.retry_available(),
        "the recorded attempts of request 1 are spent"
    );

    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(second.clone(), &mut sink, CancelToken::new())
        .await
        .expect("request 2 answers");
    assert_eq!(outcome.text, "two");
    assert!(
        !provider.retry_available(),
        "request 2 counts its own attempts, not request 1's"
    );
}

#[test]
fn event_fixture_versions_and_declared_positions_are_checked() {
    let first = request();
    let mut second = request();
    second
        .messages
        .push(ChatMessage::new(Role::Assistant, "after the tool"));

    // A version 3 document without requests[] is not a version 3 shape.
    let mut value = serde_json::to_value(multi_request_fixture(&first, &second)).expect("json");
    value["requests"] = serde_json::json!([]);
    assert!(ReplayFixture::from_json(&value.to_string())
        .unwrap_err()
        .to_string()
        .contains("must state requests[]"));

    // ...and a version 2 document may not carry them either.
    let mut value = serde_json::to_value(multi_request_fixture(&first, &second)).expect("json");
    value["formatVersion"] = serde_json::json!(REPLAY_FIXTURE_VERSION);
    assert!(ReplayFixture::from_json(&value.to_string())
        .unwrap_err()
        .to_string()
        .contains("a version 2 fixture records one request"));

    // An event recording may declare the minted tool call ids, and nothing else.
    let mut value = serde_json::to_value(fixture(&first, "scripted")).expect("json");
    value["normalizations"] = serde_json::json!([
        { "pointer": "/messages/0/text", "kind": "id", "reason": "not a tool call id" }
    ]);
    assert!(ReplayFixture::from_json(&value.to_string())
        .unwrap_err()
        .to_string()
        .contains("may declare only the loop-minted tool call ids"));
}

#[test]
fn malformed_or_credential_bearing_fixture_is_readably_rejected() {
    let malformed = ReplayFixture::from_json("{not-json")
        .unwrap_err()
        .to_string();
    assert!(malformed.contains("malformed replay fixture JSON"));
    let credential = serde_json::json!({
        "formatVersion": REPLAY_FIXTURE_VERSION, "fixtureId": "bad", "providerProtocol": "openai_chat",
        "requestMatch": {"canonicalDigest": "x"}, "responses": [],
        "headers": {"authorization": "never"}
    });
    assert!(ReplayFixture::from_json(&credential.to_string())
        .unwrap_err()
        .to_string()
        .contains("credential field"));
}

#[tokio::test]
async fn cancelled_request_emits_no_replay_data() {
    let ask = request();
    let provider = ReplayProvider::new(fixture(&ask, "responses"));
    let cancel = CancelToken::new();
    cancel.cancel("test cancellation", "test");
    let mut sink = RecordingSink::default();
    let error = provider.stream(ask, &mut sink, cancel).await.unwrap_err();
    assert_eq!(error.class, ProviderErrorClass::Cancelled);
    assert!(sink.text.is_empty());
}

struct CancellingSink {
    cancel: CancelToken,
    text: String,
}

impl pet_kernel::ports::ProviderSink for CancellingSink {
    fn on_text(&mut self, delta: &str) {
        self.text.push_str(delta);
        self.cancel.cancel("test cancellation", "test");
    }

    fn on_reasoning(&mut self, _: &str) {}
    fn on_tool_call(&mut self, _: pet_kernel::ports::ToolCallDraft) {}
    fn on_usage(&mut self, _: Usage) {}
}

#[tokio::test]
async fn cancel_during_a_replay_stream_stops_later_fragments() {
    let ask = request();
    let mut recorded = fixture(&ask, "responses");
    recorded.responses = vec![
        ReplayResponse::Text {
            delta: "first".into(),
        },
        ReplayResponse::Text {
            delta: "must not arrive".into(),
        },
        ReplayResponse::Complete {
            finish_reason: ReplayFinish::Stop,
            pruned_tool_calls: None,
        },
    ];
    let provider = ReplayProvider::new(recorded);
    let cancel = CancelToken::new();
    let mut sink = CancellingSink {
        cancel: cancel.clone(),
        text: String::new(),
    };
    let error = provider.stream(ask, &mut sink, cancel).await.unwrap_err();
    assert_eq!(error.class, ProviderErrorClass::Cancelled);
    assert_eq!(sink.text, "first");
}

#[tokio::test]
async fn virtual_clock_deadline_returns_timeout_without_waiting() {
    let mut ask = request();
    ask.deadline_ms = Some(20);
    let mut recorded = fixture(&ask, "responses");
    recorded.clock.advances_ms = vec![20];
    let provider = ReplayProvider::new(recorded);
    let mut sink = RecordingSink::default();
    let error = provider
        .stream(ask, &mut sink, CancelToken::new())
        .await
        .unwrap_err();
    assert!(error.deadline_exceeded);
    assert_eq!(provider.now_ms(), 20);
}

#[tokio::test]
async fn empty_response_and_clock_progress_have_no_wall_clock_wait() {
    let ask = request();
    let mut recorded = fixture(&ask, "openai_chat");
    recorded.responses = vec![ReplayResponse::Empty {
        finish_reason: ReplayFinish::Stop,
    }];
    recorded.clock.advances_ms = vec![250];
    let provider = ReplayProvider::new(recorded);
    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(ask, &mut sink, CancelToken::new())
        .await
        .unwrap();
    assert_eq!(outcome.text, "");
    assert_eq!(provider.now_ms(), 250);
}

fn wire_fixture() -> ReplayFixture {
    use pet_providers::provider_replay::{
        RecordedExchange, RecordedRequest, RecordedResponse, ResponseFraming,
    };
    ReplayFixture {
        format_version: REPLAY_FIXTURE_VERSION,
        fixture_id: "wire-fixture".into(),
        provider_protocol: "openai_chat".into(),
        request_match: None,
        responses: vec![],
        usage: vec![],
        faults: vec![],
        clock: ReplayClock::default(),
        retry_responses: vec![],
        provider_id: "fixture-provider".into(),
        model_id: "model".into(),
        limits: None,
        capabilities: None,
        normalizations: vec![],
        exchanges: vec![RecordedExchange {
            sequence: 1,
            request: RecordedRequest {
                method: "POST".into(),
                path: "/v1/chat/completions".into(),
                header_names: vec!["content-type".into()],
                body: serde_json::json!({"model": "model"}),
                raw_digest: "sha256:raw".into(),
                body_digest: "sha256:normalized".into(),
            },
            response: RecordedResponse {
                status: 200,
                header_names: vec![],
                body: "data: [DONE]\n\n".into(),
                body_digest: "sha256:answer".into(),
                framing: ResponseFraming::Sse,
                usage: None,
                failure: None,
                attempts: Some(1),
            },
        }],
        requests: vec![],
    }
}

#[test]
fn unknown_fields_are_ignored_and_the_version_is_enforced() {
    let base = serde_json::json!({
        "formatVersion": REPLAY_FIXTURE_VERSION,
        "fixtureId": "openai-chat-basic",
        "providerProtocol": "openai_chat",
        "providerId": "openai:m",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "requestMatch": {"canonicalDigest": "sha256:x"},
        "responses": [{"kind": "text", "delta": "hi"}]
    });
    let mut tolerant = base.clone();
    tolerant["aFieldFromTheFuture"] = serde_json::json!({"nested": [1, 2, 3]});
    let parsed =
        ReplayFixture::from_json(&tolerant.to_string()).expect("unknown fields are ignored");
    assert_eq!(parsed.fixture_id, "openai-chat-basic");

    let mut future = base;
    future["formatVersion"] = serde_json::json!(99);
    let error =
        ReplayFixture::from_json(&future.to_string()).expect_err("a version it cannot read");
    match error {
        ReplayFixtureError::Version(_) => {}
        other => panic!("expected a version refusal, got {other:?}"),
    }
}

#[test]
fn a_fixture_recording_both_shapes_is_refused() {
    let mut both = wire_fixture();
    both.responses = vec![ReplayResponse::Text {
        delta: "hello".into(),
    }];
    let error = both.validate().expect_err("one fixture answers one way");
    assert!(matches!(error, ReplayFixtureError::Invalid(_)), "{error:?}");

    let mut neither = wire_fixture();
    neither.exchanges.clear();
    let error = neither
        .validate()
        .expect_err("a fixture with nothing to answer from is refused");
    assert!(matches!(error, ReplayFixtureError::Invalid(_)), "{error:?}");
}

#[test]
fn a_wire_replay_needs_the_protocol_it_was_recorded_under() {
    struct OtherCodec;

    impl FixtureCodec for OtherCodec {
        fn protocol(&self) -> &'static str {
            "anthropic_messages"
        }

        fn encode(&self, _request: &ProviderRequest) -> serde_json::Value {
            serde_json::json!({})
        }

        fn decode(
            &self,
            _request: &ProviderRequest,
            _body: &str,
            _sink: &mut dyn ProviderSink,
        ) -> Result<pet_kernel::ports::ProviderOutcome, pet_providers::StreamFault> {
            unreachable!("a fixture that cannot be replayed is never replayed")
        }
    }

    let error = ReplayProvider::wired(wire_fixture(), std::sync::Arc::new(OtherCodec))
        .expect_err("the bodies would not mean the same thing");
    assert!(
        error.to_string().contains("would not mean the same thing"),
        "{error}"
    );
}

#[test]
fn the_workspace_root_is_a_declared_digest_normalization() {
    let one = {
        let mut ask = request();
        ask.messages = vec![ChatMessage::new(
            Role::System,
            "The workspace root is D:/checkouts/one/workspace. Read a.txt there.",
        )];
        ask
    };
    let two = {
        let mut ask = request();
        ask.messages = vec![ChatMessage::new(
            Role::System,
            "The workspace root is /home/someone/two/workspace. Read a.txt there.",
        )];
        ask
    };
    // The strict digest binds the request to the checkout it was taken in.
    assert_ne!(
        ReplayFixture::request_digest(&one).unwrap(),
        ReplayFixture::request_digest(&two).unwrap()
    );
    // The declared normalization makes the same turn the same digest in both.
    assert_eq!(
        ReplayFixture::request_digest_with_workspace(&one, "D:/checkouts/one/workspace").unwrap(),
        ReplayFixture::request_digest_with_workspace(&two, "/home/someone/two/workspace").unwrap()
    );
    // A Windows spelling of the same root is normalized too.
    assert_eq!(
        ReplayFixture::request_digest_with_workspace(&one, "D:/checkouts/one/workspace").unwrap(),
        ReplayFixture::request_digest_with_workspace(&one, r"D:\checkouts\one\workspace").unwrap()
    );
}
