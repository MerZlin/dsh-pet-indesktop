//! The port's two caller-owned bounds, at the provider boundary (H0-A10, H0-A11).
//!
//! A retry inside an adapter is a request on the wire, and the caller's request ceiling
//! is spent by requests. Before these tests the adapter retried in a private loop that
//! nobody could see from outside `Provider::stream`: a turn with `maxModelRequests: 1`
//! could put three requests on the endpoint while the ledger recorded one, and the
//! call's wall clock was the endpoint's own timeout rather than the bound the caller set.
//!
//! What is asserted here is only what the port promises:
//!
//! * `attempts_remaining` caps the HTTP requests one `stream` call makes, and the count it
//!   spent comes back on both exits — the answer and the failure;
//! * `deadline_ms` bounds the whole call, retries and backoff waits included, and a call
//!   that ends because of it says so (`deadline_exceeded`) instead of looking like an
//!   endpoint failure;
//! * a failure carries the stage it came from and the usage the attempt had already
//!   observed.
//!
//! Every endpoint here is a real `127.0.0.1` fixture. No credential and no outside
//! network: nothing in this file can reach a real provider.

// The retry-gated tests are the only users of a few helpers in an ablated build, so
// the dead-code lint is turned off exactly there: silencing it unconditionally would
// also hide a helper the default build stopped using.
#![cfg_attr(not(feature = "retry"), allow(dead_code))]

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use pet_kernel::cancel::CancelToken;
use pet_kernel::ports::{
    ChatMessage, ModelLimits, Provider, ProviderError, ProviderErrorStage, ProviderRequest,
    RecordingSink, Role,
};
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use pet_providers::transport::{with_retry_waiter, RetryWaiter};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

/// A usage object and then no terminator: the shape that has a measurement to keep.
const USAGE_THEN_DROP: &str = "data: {\"choices\":[{\"delta\":{\"content\":\"half\"}}]}\n\n\
data: {\"usage\":{\"prompt_tokens\":11,\"completion_tokens\":3,\"total_tokens\":14}}\n\n";

#[derive(Clone, Copy)]
enum Reply {
    /// `503` with nothing else: retryable, and it never answers.
    Unavailable,
    /// `429` asking for a wait this long; every attempt gets it.
    RateLimited(&'static str),
    /// `200` with this stream, then the connection closes.
    Sse(&'static str),
    /// `200` with this stream after a delay, then the connection closes.
    SseAfter(&'static str, Duration),
    /// Accept the request and say nothing for this long, then close.
    Silent(Duration),
}

struct Endpoint {
    base_url: String,
    requests: Arc<AtomicUsize>,
}

impl Endpoint {
    async fn start(reply: Reply) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let requests = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&requests);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                counter.fetch_add(1, Ordering::SeqCst);
                tokio::spawn(async move {
                    let Some(stream) = read_request(stream).await else {
                        return;
                    };
                    match reply {
                        Reply::Unavailable => {
                            respond(stream, "503 Service Unavailable", "").await;
                        }
                        Reply::RateLimited(after) => {
                            respond(
                                stream,
                                &format!("429 Too Many Requests\r\nRetry-After: {after}"),
                                "",
                            )
                            .await;
                        }
                        Reply::Sse(body) => respond(stream, "200 OK", body).await,
                        Reply::SseAfter(body, delay) => {
                            tokio::time::sleep(delay).await;
                            respond(stream, "200 OK", body).await;
                        }
                        Reply::Silent(stall) => {
                            tokio::time::sleep(stall).await;
                            drop(stream);
                        }
                    }
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            requests,
        }
    }

    fn requests(&self) -> usize {
        self.requests.load(Ordering::SeqCst)
    }

    fn provider(&self) -> Arc<OpenAiCompatProvider> {
        let limits = ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8_192,
        };
        let config = OpenAiCompatConfig::new(&self.base_url, "loopback-model", limits);
        Arc::new(
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider"),
        )
    }
}

async fn read_request(mut stream: TcpStream) -> Option<TcpStream> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 4_096];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return None,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = buffer.windows(4).position(|window| window == b"\r\n\r\n") {
            break at + 4;
        }
        if buffer.len() > 1024 * 1024 {
            return None;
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
    Some(stream)
}

async fn respond(mut stream: TcpStream, status: &str, body: &str) {
    let response = format!(
        "HTTP/1.1 {status}\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\
         Connection: close\r\n\r\n{body}",
        body.len()
    );
    let _ = stream.write_all(response.as_bytes()).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

fn request(attempts_remaining: u32, deadline_ms: Option<u64>) -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".to_string(),
        provider_id: "openai-compatible:test".to_string(),
        model_id: "loopback-model".to_string(),
        messages: vec![ChatMessage::new(Role::User, "go")],
        tools: vec![],
        max_tokens: 256,
        reasoning_enabled: true,
        attempts_remaining,
        deadline_ms,
    }
}

/// **A10.** One attempt of budget means one request on the wire, and the failure reports
/// the single attempt it spent.
#[tokio::test]
async fn an_attempt_budget_of_one_puts_one_request_on_the_wire() {
    let endpoint = Endpoint::start(Reply::Unavailable).await;
    let provider = endpoint.provider();
    let mut sink = RecordingSink::default();
    let error = provider
        .stream(request(1, None), &mut sink, CancelToken::new())
        .await
        .expect_err("a 503 is not an answer");

    assert_eq!(
        endpoint.requests(),
        1,
        "the caller allowed one attempt and the endpoint saw {} request(s)",
        endpoint.requests()
    );
    assert_eq!(
        error.attempts, 1,
        "the failure has to report the request it spent"
    );
    assert_eq!(
        error.stage,
        Some(ProviderErrorStage::Header),
        "a 503 is a verdict at the header stage: {error:?}"
    );
}

/// **A10.** A budget of three is three requests, not four: the adapter's own retry policy
/// is capped by what the caller has left.
#[cfg(feature = "retry")]
#[tokio::test]
async fn the_attempt_budget_caps_the_adapters_own_retry_policy() {
    let endpoint = Endpoint::start(Reply::Unavailable).await;
    let provider = endpoint.provider();
    let mut sink = RecordingSink::default();
    let error = provider
        .stream(request(3, None), &mut sink, CancelToken::new())
        .await
        .expect_err("a 503 is not an answer");

    assert_eq!(
        endpoint.requests(),
        3,
        "three attempts of budget, {} request(s) sent",
        endpoint.requests()
    );
    assert_eq!(error.attempts, 3);
}

/// **A10, the other end.** A call that answered after a retry reports how many attempts it
/// took, so the loop can book the requests the endpoint actually saw.
#[cfg(feature = "retry")]
#[tokio::test]
async fn an_answer_reports_the_attempts_that_reached_the_endpoint() {
    let endpoint = Endpoint::start(Reply::Unavailable).await;
    let provider = endpoint.provider();
    let mut sink = RecordingSink::default();
    let waiter = RetryWaiter::new(|_| Box::pin(async {}));
    let error = with_retry_waiter(
        waiter,
        provider.stream(request(u32::MAX, None), &mut sink, CancelToken::new()),
    )
    .await
    .expect_err("every attempt is a 503");
    assert_eq!(
        endpoint.requests(),
        6,
        "with no caller ceiling the adapter's own policy (five retries) decides"
    );
    assert_eq!(error.attempts, 6);
}

/// The default provider config carries no whole-request absolute timeout, so a healthy
/// slow response is not cut by a hidden reqwest total timeout. An explicit non-zero
/// timeout still works (covered by `cancel_and_error_body`).
#[cfg(feature = "retry")]
#[tokio::test]
async fn the_default_provider_client_has_no_whole_request_timeout() {
    let endpoint = Endpoint::start(Reply::SseAfter(
        "data: {\"choices\":[{\"delta\":{\"content\":\"slow\"}}]}

data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}

data: [DONE]

",
        Duration::from_millis(250),
    ))
    .await;
    let provider = endpoint.provider();
    assert_eq!(
        OpenAiCompatConfig::new(
            "http://127.0.0.1:1",
            "loopback-model",
            ModelLimits {
                context_window: 131_072,
                max_output_tokens: 8_192,
            },
        )
        .request_timeout_ms,
        0,
        "the default provider config states no per-request timeout"
    );
    let mut sink = RecordingSink::default();
    let started = Instant::now();
    let outcome = provider
        .stream(request(u32::MAX, None), &mut sink, CancelToken::new())
        .await
        .expect("a slow-but-successful response is not cut");
    assert_eq!(outcome.text, "slow");
    assert!(
        started.elapsed() >= Duration::from_millis(200),
        "the response really waited"
    );
}

/// **A11.** A deadline bounds the wait for the response headers: the endpoint accepts the
/// connection and then says nothing, and the call has to end at its own bound rather than
/// at the configured request timeout.
#[tokio::test]
async fn a_deadline_bounds_a_stalled_endpoint() {
    let endpoint = Endpoint::start(Reply::Silent(Duration::from_secs(3))).await;
    let provider = endpoint.provider();
    let mut sink = RecordingSink::default();

    let started = Instant::now();
    let error = provider
        .stream(request(u32::MAX, Some(200)), &mut sink, CancelToken::new())
        .await
        .expect_err("a silent endpoint is not an answer");
    let took = started.elapsed();

    assert!(
        took < Duration::from_millis(1_500),
        "a 200 ms deadline took {took:?}: the call waited for the endpoint instead of its \
         own bound"
    );
    assert!(
        error.deadline_exceeded,
        "the end of the caller's deadline is not an endpoint failure: {error:?}"
    );
    assert_eq!(error.stage, Some(ProviderErrorStage::Timeout));
    assert_eq!(error.attempts, 1);
}

/// **A11.** The deadline covers the backoff between attempts too: a `Retry-After` longer
/// than what is left is not a wait, it is the deadline.
#[cfg(feature = "retry")]
#[tokio::test]
async fn a_deadline_bounds_the_backoff_between_attempts() {
    let endpoint = Endpoint::start(Reply::RateLimited("5")).await;
    let provider = endpoint.provider();
    let mut sink = RecordingSink::default();

    let started = Instant::now();
    let error = provider
        .stream(request(4, Some(400)), &mut sink, CancelToken::new())
        .await
        .expect_err("a 429 asking for five seconds cannot be answered inside 400 ms");
    let took = started.elapsed();

    assert!(
        took < Duration::from_secs(2),
        "the backoff walked past the deadline: {took:?}"
    );
    assert!(
        error.deadline_exceeded,
        "the call ended because its own clock ran out: {error:?}"
    );
    // One attempt was made; the second was never sent, because the wait before it could
    // not fit inside the bound.
    assert_eq!(endpoint.requests(), 1);
    assert_eq!(error.attempts, 1);
}

/// **A20.** A failure carries the stage it came from and the usage the attempt had already
/// observed — the two facts the loop needs to book the request honestly.
#[tokio::test]
async fn a_stream_failure_carries_its_stage_and_the_usage_it_saw() {
    let endpoint = Endpoint::start(Reply::Sse(USAGE_THEN_DROP)).await;
    let provider = endpoint.provider();
    let mut sink = RecordingSink::default();
    let error: ProviderError = provider
        .stream(request(u32::MAX, None), &mut sink, CancelToken::new())
        .await
        .expect_err("a stream without its terminator is a truncated answer");

    assert_eq!(
        error.stage,
        Some(ProviderErrorStage::Stream),
        "the status line arrived, so this is a stream-stage failure: {error:?}"
    );
    let observed = error
        .observed_usage
        .as_ref()
        .expect("the stream reported usage before it broke");
    assert_eq!(observed.input_tokens, 11);
    assert_eq!(observed.output_tokens, 3);
    assert!(observed.is_measured());
    let booked = error.usage_for_ledger();
    assert!(
        booked.is_measured(),
        "the ledger books the measurement, not an absence: {booked:?}"
    );
    assert_eq!(error.attempts, 1);
}

/// **A20, the control.** A request that never got a body books an absence, and the absence
/// is the one that stage may claim.
#[tokio::test]
async fn a_header_stage_failure_books_the_absence_it_can_claim() {
    let endpoint = Endpoint::start(Reply::Unavailable).await;
    let provider = endpoint.provider();
    let mut sink = RecordingSink::default();
    let error = provider
        .stream(request(1, None), &mut sink, CancelToken::new())
        .await
        .expect_err("a 503 is not an answer");

    let booked = error.usage_for_ledger();
    assert!(!booked.is_measured());
    assert_eq!(
        booked
            .missing
            .as_ref()
            .map(|missing| missing.reason.as_str()),
        Some("http_error_no_body"),
        "no body arrived, so that is the fact"
    );
    // And the stage that must not make that claim: with a stream that broke, the absence
    // is "the provider did not report", never "no body".
    assert_eq!(
        ProviderErrorStage::Stream.usage_missing_reason(),
        "provider_did_not_report"
    );
}
