//! The retry policy against a real endpoint on `127.0.0.1`.
//!
//! The classification and the backoff are unit-tested as pure functions; what
//! those tests cannot show is the thing the fix is for — that a 400 costs one
//! request and a 429 costs two, that the wait honours `Retry-After`, and that a
//! cancelled turn stops sending. So each case here starts a throwaway HTTP
//! server on an ephemeral port, counts the requests that arrive, and asserts the
//! count. Nothing leaves the loopback interface and no external dependency is
//! involved.
//!
//! P1-15: the whole file is gated on the `retry` capability, because every count it
//! asserts is a count the ablation removes. What the ablated build does instead is asserted
//! in `tests/ablation_switch.rs`, so neither configuration is left unproven.

#![cfg(feature = "retry")]

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pet_kernel::ports::{
    ModelLimits, Provider, ProviderError, ProviderErrorClass, ProviderOutcome, RecordingSink,
};
use pet_kernel::CancelToken;
use pet_providers::openai::{sample_request, OpenAiCompatConfig, OpenAiCompatProvider};
use pet_providers::transport::{with_retry_waiter, RetryWaiter};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

/// One usable SSE answer, so the "positive control" runs are real completions
/// and not just non-errors.
const OK_STREAM: &str = "data: {\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\n\
data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n\
data: [DONE]\n\n";

/// What the fixture answers with, one entry per request. The last entry repeats
/// once the queue is down to one, which is how "always 503" is spelled.
#[derive(Clone, Copy, Debug)]
enum Reply {
    /// A complete, usable stream.
    Stream,
    Body(&'static str),
    TruncatedBody,
    /// An error status, with an optional `Retry-After` header value.
    Status {
        code: u16,
        retry_after: Option<&'static str>,
    },
    /// The request is read to its end and the connection is closed without a
    /// single response byte (FIN): the client fails at the header stage.
    CloseBeforeHeaders,
}

/// A loopback HTTP server that counts requests and answers from a script.
struct Fixture {
    base_url: String,
    requests: Arc<AtomicUsize>,
}

impl Fixture {
    async fn start(replies: Vec<Reply>) -> Fixture {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let requests = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&requests);
        let replies = Arc::new(Mutex::new(replies));
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                counter.fetch_add(1, Ordering::SeqCst);
                let reply = {
                    let mut queue = replies.lock().expect("reply queue");
                    if queue.len() > 1 {
                        queue.remove(0)
                    } else {
                        queue.first().copied().unwrap_or(Reply::Stream)
                    }
                };
                tokio::spawn(serve(stream, reply));
            }
        });
        Fixture {
            base_url: format!("http://{address}"),
            requests,
        }
    }

    fn requests(&self) -> usize {
        self.requests.load(Ordering::SeqCst)
    }

    fn provider(&self) -> OpenAiCompatProvider {
        let limits = ModelLimits::declared(131_072, 8_192).expect("declared limits");
        let config = OpenAiCompatConfig::new(&self.base_url, "test-model", limits);
        OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider")
    }
}

fn response_bytes(reply: Reply) -> Vec<u8> {
    match reply {
        Reply::CloseBeforeHeaders => unreachable!("closed before a response was written"),
        Reply::Stream => response_bytes(Reply::Body(OK_STREAM)),
        Reply::TruncatedBody => {
            b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\nConnection: close\r\n\r\n".to_vec()
        }
        Reply::Body(body) => format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        )
        .into_bytes(),
        Reply::Status { code, retry_after } => {
            let body = format!("{{\"error\":{{\"message\":\"scripted {code}\"}}}}");
            let mut head = format!(
                "HTTP/1.1 {code} Scripted\r\nContent-Type: application/json\r\n\
Content-Length: {}\r\nConnection: close\r\n",
                body.len()
            );
            if let Some(value) = retry_after {
                head.push_str(&format!("Retry-After: {value}\r\n"));
            }
            head.push_str("\r\n");
            let mut bytes = head.into_bytes();
            bytes.extend_from_slice(body.as_bytes());
            bytes
        }
    }
}

/// Answers one connection.
///
/// The whole request is read before the answer is written so that closing the
/// socket cannot reset the response the client is still reading.
async fn serve(mut stream: TcpStream, reply: Reply) {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 1_024];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = find(&buffer, b"\r\n\r\n") {
            break at + 4;
        }
        if buffer.len() > 64 * 1_024 {
            return;
        }
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_ascii_lowercase();
    let declared: usize = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length:"))
        .and_then(|value| value.trim().parse().ok())
        .unwrap_or(0);
    while buffer.len() < head_end + declared {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => break,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
    }
    if matches!(reply, Reply::CloseBeforeHeaders) {
        return;
    }
    let _ = stream.write_all(&response_bytes(reply)).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

async fn run(fixture: &Fixture, cancel: CancelToken) -> Result<ProviderOutcome, ProviderError> {
    let provider = fixture.provider();
    let mut sink = RecordingSink::default();
    with_retry_waiter(
        RetryWaiter::new(|_| Box::pin(std::future::ready(()))),
        provider.stream(sample_request(), &mut sink, cancel),
    )
    .await
}

/// A control reply pair: one retryable failure, then a real answer.
///
/// `Retry-After: 0` is a legal header value and keeps the control fast, which is
/// what lets these tests show "this path *can* ask twice" without paying a
/// second of backoff for the privilege.
fn one_retry_then_success(code: u16) -> Vec<Reply> {
    vec![
        Reply::Status {
            code,
            retry_after: Some("0"),
        },
        Reply::Stream,
    ]
}

#[tokio::test]
async fn a_two_hundred_stream_completes_in_one_request() {
    // The fixture's own control: if this ever fails, every "N requests" assertion
    // below is measuring a broken endpoint rather than the retry policy.
    let fixture = Fixture::start(vec![Reply::Stream]).await;
    let outcome = run(&fixture, CancelToken::new())
        .await
        .expect("a 200 completes");
    assert_eq!(outcome.text, "ok");
    assert_eq!(fixture.requests(), 1);
}

const SERVER_ERROR: &str = "data: {\"error\":{\"type\":\"server_error\",\"message\":\"busy\"}}\n\n";

async fn assert_stream_retry(reply: Reply) {
    use pet_kernel::ports::{AttemptLedger, ProviderErrorStage, ATTEMPT_LEDGER};

    let fixture = Fixture::start(vec![reply, Reply::Stream]).await;
    let ledger = AttemptLedger::new(10, 100);
    let outcome = ATTEMPT_LEDGER
        .scope(ledger.clone(), run(&fixture, CancelToken::new()))
        .await
        .expect("second stream recovers");
    assert_eq!(outcome.text, "ok");
    assert_eq!(outcome.attempts, 2);
    assert_eq!(fixture.requests(), 2);
    let sent = ledger.sent();
    assert_eq!(sent.len(), 2);
    assert_eq!(sent[0].failure_stage, Some(ProviderErrorStage::Stream));
    assert_eq!(sent[1].failure_stage, None);
}

#[tokio::test]
async fn first_frame_server_error_retries() {
    assert_stream_retry(Reply::Body(SERVER_ERROR)).await;
    assert_stream_retry(Reply::Body(
        "data: {\"error\":{\"code\":\"server_error\"}}\n\ndata: [DONE]\n\n",
    ))
    .await;
    assert_stream_retry(Reply::Body(
        "data: {\"error\":{\"type\":\"upstream_error\",\"message\":\"Response ended before completion\"}}\n\n",
    ))
    .await;
}

#[tokio::test]
async fn empty_stream_retries_on_eof_and_short_read() {
    assert_stream_retry(Reply::Body("")).await;
    assert_stream_retry(Reply::TruncatedBody).await;
}

#[tokio::test]
async fn a_finish_marker_without_content_or_tool_fragments_retries_a_broken_stream() {
    assert_stream_retry(Reply::Body(
        "data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n",
    ))
    .await;
}

#[tokio::test]
async fn an_empty_usage_object_does_not_block_a_retry_without_content() {
    assert_stream_retry(Reply::Body(
        "data: {\"usage\":{}}\n\ndata: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n",
    ))
    .await;
}

#[tokio::test]
async fn stream_retry_shares_the_header_attempt_limit() {
    let fixture = Fixture::start(vec![
        Reply::Status {
            code: 503,
            retry_after: Some("0"),
        },
        Reply::Body(SERVER_ERROR),
        Reply::Stream,
    ])
    .await;
    let mut request = sample_request();
    request.attempts_remaining = 2;
    let error = fixture
        .provider()
        .stream(request, &mut RecordingSink::default(), CancelToken::new())
        .await
        .unwrap_err();
    assert_eq!(error.class, ProviderErrorClass::ServerError);
    assert_eq!(error.attempts, 2);
    assert_eq!(fixture.requests(), 2);
}

#[tokio::test]
async fn stream_retry_stops_at_output_usage_tool_fragments_or_permanent_errors() {
    for body in [
        "data: {\"choices\":[{\"delta\":{\"content\":\"partial\"}}]}\n\n",
        "data: {\"choices\":[{\"delta\":{\"reasoning\":\"thinking\"}}]}\n\n",
        "data: {\"choices\":[{\"delta\":{\"reasoning_content\":null,\"reasoning\":\"plan\"}}]}\n\ndata: {\"error\":{\"type\":\"upstream_error\"}}\n\n",
        "data: {\"choices\":[{\"delta\":{\"reasoning_content\":\"\",\"reasoning\":\"plan\"}}]}\n\ndata: {\"error\":{\"type\":\"upstream_error\"}}\n\n",
        "data: {\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0}]}}]}\n\n",
        "data: {\"usage\":{\"prompt_tokens\":9}}\n\n",
        "data: {\"choices\":[{\"delta\":{\"content\":\"partial\"},\"finish_reason\":\"stop\"}]}\n\n",
        "data: {\"choices\":[{\"delta\":{\"reasoning\":\"plan\"},\"finish_reason\":\"stop\"}]}\n\n",
        "data: {\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0}]},\"finish_reason\":\"tool_calls\"}]}\n\n",
        "data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: {\"usage\":{\"prompt_tokens\":9}}\n\n",
        "data: {\"error\":{\"message\":\"server_error\",\"type\":\"invalid_request_error\"}}\n\n",
        "data: {\"choices\":[{\"delta\":{\"content\":\"partial\"}}]}\n\ndata: {\"error\":{\"type\":\"upstream_error\"}}\n\n",
        "data: {\"error\":{\"code\":\"insufficient_quota\",\"type\":\"server_error\"}}\n\n",
    ] {
        let fixture = Fixture::start(vec![Reply::Body(body), Reply::Stream]).await;
        let error = run(&fixture, CancelToken::new()).await.unwrap_err();
        assert_eq!(error.attempts, 1, "{body}");
        assert_eq!(fixture.requests(), 1, "{body}");
    }
}

#[tokio::test]
async fn http_408_retries_within_the_same_attempt_budget() {
    let fixture = Fixture::start(one_retry_then_success(408)).await;
    let outcome = run(&fixture, CancelToken::new())
        .await
        .expect("408 then 200");
    assert_eq!(outcome.attempts, 2);
    assert_eq!(fixture.requests(), 2);
}

#[tokio::test]
async fn a_bad_request_is_reported_after_exactly_one_request() {
    let fixture = Fixture::start(vec![Reply::Status {
        code: 400,
        retry_after: None,
    }])
    .await;
    let error = run(&fixture, CancelToken::new())
        .await
        .expect_err("a 400 is a failure");
    assert_eq!(error.class, ProviderErrorClass::RequestRejected);
    assert!(
        error.message.contains("400"),
        "the endpoint's own diagnosis survives: {}",
        error.message
    );
    assert_eq!(
        fixture.requests(),
        1,
        "a rejected request is a verdict: it is not asked again"
    );

    // Positive control on the same path: make the class retryable and the very
    // same code asks twice, so `requests() == 1` above is a decision and not a
    // counter that cannot move.
    let control = Fixture::start(one_retry_then_success(429)).await;
    let outcome = run(&control, CancelToken::new())
        .await
        .expect("the retry succeeds");
    assert_eq!(outcome.text, "ok");
    assert_eq!(control.requests(), 2, "a retryable class is asked again");
}

#[tokio::test]
async fn a_not_found_is_reported_after_exactly_one_request() {
    let fixture = Fixture::start(vec![Reply::Status {
        code: 404,
        retry_after: None,
    }])
    .await;
    let error = run(&fixture, CancelToken::new())
        .await
        .expect_err("a 404 is a failure");
    assert_eq!(error.class, ProviderErrorClass::RequestRejected);
    assert_eq!(fixture.requests(), 1, "a 404 is not asked again");

    // Positive control: a 5xx, which is the same "one request, many attempts"
    // shape but a retryable class, does go back to the endpoint.
    let control = Fixture::start(one_retry_then_success(503)).await;
    let outcome = run(&control, CancelToken::new())
        .await
        .expect("the retry succeeds");
    assert_eq!(outcome.text, "ok");
    assert_eq!(control.requests(), 2);
}

#[tokio::test]
async fn a_rate_limit_is_retried_after_the_interval_the_endpoint_asked_for() {
    let (outcome, waits) = run_recording_waits(vec![
        Reply::Status {
            code: 429,
            retry_after: Some("30"),
        },
        Reply::Stream,
    ])
    .await;
    assert_eq!(outcome.unwrap().attempts, 2);
    assert_eq!(waits, [Duration::from_secs(30)]);

    let (outcome, waits) = run_recording_waits(vec![
        Reply::Status {
            code: 429,
            retry_after: None,
        },
        Reply::Stream,
    ])
    .await;
    assert_eq!(outcome.unwrap().attempts, 2);
    assert_eq!(waits.len(), 1);
    assert!((Duration::from_millis(450)..=Duration::from_millis(550)).contains(&waits[0]));
}

async fn run_recording_waits(
    replies: Vec<Reply>,
) -> (Result<ProviderOutcome, ProviderError>, Vec<Duration>) {
    let fixture = Fixture::start(replies).await;
    let waited = Arc::new(Mutex::new(Vec::new()));
    let recorder = Arc::clone(&waited);
    let waiter = RetryWaiter::new(move |duration| {
        recorder.lock().unwrap().push(duration);
        Box::pin(std::future::ready(()))
    });
    let provider = fixture.provider();
    let mut sink = RecordingSink::default();
    let result = with_retry_waiter(
        waiter,
        provider.stream(sample_request(), &mut sink, CancelToken::new()),
    )
    .await;
    let waits = waited.lock().unwrap().clone();
    assert_eq!(fixture.requests(), waits.len() + 1);
    (result, waits)
}

#[tokio::test]
async fn the_retry_backoff_is_waited_on_the_injected_waiter() {
    let (outcome, waits) = tokio::time::timeout(
        Duration::from_secs(3),
        run_recording_waits(vec![
            Reply::Status {
                code: 503,
                retry_after: Some("120"),
            },
            Reply::Body(SERVER_ERROR),
            Reply::Stream,
        ]),
    )
    .await
    .expect("virtual backoff must not wait 120 real seconds");
    let outcome = outcome.unwrap();
    assert_eq!(outcome.text, "ok");
    assert_eq!(outcome.attempts, 3);
    assert_eq!(waits.len(), 2);
    assert_eq!(waits[0], Duration::from_secs(120));
    assert!((Duration::from_millis(900)..=Duration::from_millis(1100)).contains(&waits[1]));
}

#[tokio::test]
async fn persistent_server_failures_stop_after_the_retry_bound() {
    let (outcome, waits) = run_recording_waits(vec![Reply::Status {
        code: 503,
        retry_after: None,
    }])
    .await;
    let error = outcome.expect_err("503 never succeeds");
    assert_eq!(error.class, ProviderErrorClass::ServerError);
    assert_eq!(error.attempts, 6);
    assert_eq!(waits.len(), 5);
    for (index, wait) in waits.iter().enumerate() {
        let base = Duration::from_millis(500 << index);
        assert!((base.mul_f64(0.9)..=base.mul_f64(1.1)).contains(wait));
    }

    // Positive control: the same endpoint failing once and then answering does
    // complete, so the failure above is "it never recovered", not "5xx is fatal".
    let recovering = Fixture::start(vec![
        Reply::Status {
            code: 503,
            retry_after: None,
        },
        Reply::Stream,
    ])
    .await;
    let outcome = run(&recovering, CancelToken::new())
        .await
        .expect("503 then 200 completes");
    assert_eq!(outcome.text, "ok");
    assert_eq!(recovering.requests(), 2);
}

#[tokio::test]
async fn a_refused_connection_is_retryable_and_bounded() {
    // Bind and drop: the port is now guaranteed to have had a listener and to have
    // none, so connecting is refused rather than slow.
    let address = {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        listener.local_addr().expect("local address")
    };
    let limits = ModelLimits::declared(131_072, 8_192).expect("declared limits");
    let config = OpenAiCompatConfig::new(&format!("http://{address}"), "test-model", limits);
    let provider =
        OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
    let mut sink = RecordingSink::default();
    let error = with_retry_waiter(
        RetryWaiter::new(|_| Box::pin(std::future::ready(()))),
        provider.stream(sample_request(), &mut sink, CancelToken::new()),
    )
    .await
    .expect_err("nothing is listening");
    assert_eq!(error.class, ProviderErrorClass::Transport);
    assert_eq!(error.attempts, 6);

    // Positive control: the identical call against a live endpoint completes, so
    // the Transport class above comes from the absence of a listener and not from
    // the request shape.
    let live = Fixture::start(vec![Reply::Stream]).await;
    let outcome = run(&live, CancelToken::new())
        .await
        .expect("the same call against a live endpoint completes");
    assert_eq!(outcome.text, "ok");
}

#[tokio::test]
async fn cancelling_during_the_backoff_sends_nothing_further() {
    // The endpoint asks for a second; the turn is cancelled while that wait runs.
    let fixture = Fixture::start(vec![Reply::Status {
        code: 429,
        retry_after: Some("1"),
    }])
    .await;
    let cancel = CancelToken::new();
    let token = cancel.clone();
    let waiter = RetryWaiter::new(move |delay| {
        assert_eq!(delay, Duration::from_secs(1));
        token.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        Box::pin(std::future::pending())
    });
    let provider = fixture.provider();
    let mut sink = RecordingSink::default();
    let error = with_retry_waiter(waiter, provider.stream(sample_request(), &mut sink, cancel))
        .await
        .expect_err("the turn was cancelled");
    assert_eq!(error.class, ProviderErrorClass::Cancelled);
    assert_eq!(fixture.requests(), 1);

    // Positive control: the same fixture, not cancelled, does produce the second
    // request — so the count above is the cancellation's doing.
    let control = Fixture::start(vec![
        Reply::Status {
            code: 429,
            retry_after: Some("1"),
        },
        Reply::Stream,
    ])
    .await;
    let outcome = run(&control, CancelToken::new())
        .await
        .expect("the retry succeeds when nobody cancels");
    assert_eq!(outcome.text, "ok");
    assert_eq!(control.requests(), 2);
}

#[tokio::test]
async fn an_already_cancelled_turn_sends_nothing_at_all() {
    let fixture = Fixture::start(vec![Reply::Stream]).await;
    let cancel = CancelToken::new();
    cancel.cancel("user_stop", "2026-01-01T00:00:00.000Z");
    let error = run(&fixture, cancel)
        .await
        .expect_err("a cancelled turn does not call the model");
    assert_eq!(error.class, ProviderErrorClass::Cancelled);
    assert_eq!(
        fixture.requests(),
        0,
        "not one request reaches the endpoint"
    );

    // Positive control: the same fixture with a live token does get its request.
    let control = Fixture::start(vec![Reply::Stream]).await;
    run(&control, CancelToken::new())
        .await
        .expect("a live token completes");
    assert_eq!(control.requests(), 1);
}

// -- A send failure after the request was read is retried as transport ------------

#[tokio::test]
async fn a_header_stage_close_after_the_request_was_read_is_retried_as_transport() {
    // The endpoint accepted the connection and read the whole request before closing
    // without a status line. `reqwest::Client::execute` reports that as a transport
    // error, so the adapter retries it under the retry policy just like every other
    // send failure; a transient proxy reset must not abandon a long turn.
    let fixture = Fixture::start(vec![Reply::CloseBeforeHeaders, Reply::Stream]).await;
    let outcome = run(&fixture, CancelToken::new())
        .await
        .expect("a closed connection before headers is retried and the second reply succeeds");
    assert_eq!(outcome.finish_reason, pet_kernel::event::FinishReason::Stop);
    assert_eq!(outcome.attempts, 2, "the second attempt is counted");
    assert_eq!(
        fixture.requests(),
        2,
        "the transport failure is retried once here"
    );
}
