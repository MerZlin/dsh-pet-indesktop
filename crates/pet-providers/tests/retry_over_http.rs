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
use std::time::{Duration, Instant};

use pet_kernel::ports::{
    ModelLimits, Provider, ProviderError, ProviderErrorClass, ProviderOutcome, RecordingSink,
};
use pet_kernel::CancelToken;
use pet_providers::openai::{sample_request, OpenAiCompatConfig, OpenAiCompatProvider};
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
    /// An error status, with an optional `Retry-After` header value.
    Status {
        code: u16,
        retry_after: Option<&'static str>,
    },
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
        Reply::Stream => format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
Content-Length: {}\r\nConnection: close\r\n\r\n{OK_STREAM}",
            OK_STREAM.len()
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
    provider.stream(sample_request(), &mut sink, cancel).await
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
    let fixture = Fixture::start(vec![
        Reply::Status {
            code: 429,
            retry_after: Some("1"),
        },
        Reply::Stream,
    ])
    .await;
    let started = Instant::now();
    let outcome = run(&fixture, CancelToken::new())
        .await
        .expect("the second attempt succeeds");
    let elapsed = started.elapsed();
    assert_eq!(outcome.text, "ok");
    assert_eq!(fixture.requests(), 2, "one rate-limited request, one retry");
    assert!(
        elapsed >= Duration::from_secs(1),
        "the second the header asked for was waited: {elapsed:?}"
    );
    assert!(
        elapsed < Duration::from_secs(2),
        "and no longer than that: {elapsed:?}"
    );

    // Positive control for the same measurement: without the header the wait is
    // our own backoff (500 ms ± 10 % for the first retry), which is strictly
    // less than the second the header bought above. Same code, same fixture,
    // different header.
    let unheaded = Fixture::start(vec![
        Reply::Status {
            code: 429,
            retry_after: None,
        },
        Reply::Stream,
    ])
    .await;
    let started = Instant::now();
    run(&unheaded, CancelToken::new())
        .await
        .expect("the retry succeeds");
    let unheaded_elapsed = started.elapsed();
    assert_eq!(unheaded.requests(), 2);
    assert!(
        unheaded_elapsed >= Duration::from_millis(400),
        "the local backoff is not zero either: {unheaded_elapsed:?}"
    );
    assert!(
        unheaded_elapsed < Duration::from_secs(1),
        "without a header the wait is our 500 ms, not the endpoint's second: \
         {unheaded_elapsed:?}"
    );
}

#[tokio::test]
async fn persistent_server_failures_stop_after_the_retry_bound() {
    let fixture = Fixture::start(vec![Reply::Status {
        code: 503,
        retry_after: None,
    }])
    .await;
    let started = Instant::now();
    let error = run(&fixture, CancelToken::new())
        .await
        .expect_err("503 never succeeds");
    let elapsed = started.elapsed();
    assert_eq!(error.class, ProviderErrorClass::ServerError);
    assert_eq!(
        fixture.requests(),
        4,
        "the first request plus three retries, and then it stops"
    );
    assert!(
        elapsed >= Duration::from_secs(3),
        "the three backoffs were actually waited: {elapsed:?}"
    );
    assert!(
        elapsed < Duration::from_secs(8),
        "and the fourth request never came: {elapsed:?}"
    );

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
    // What one refused connect costs on this host. Windows spends ~2 s on a
    // refused loopback connect, so the attempt bound cannot be read off the clock
    // without knowing that — measuring it here keeps the assertion meaningful on
    // any platform instead of hard-coding one platform's latency.
    let single = Instant::now();
    assert!(
        TcpStream::connect(address).await.is_err(),
        "the port must have no listener"
    );
    let single = single.elapsed();
    let limits = ModelLimits::declared(131_072, 8_192).expect("declared limits");
    let config = OpenAiCompatConfig::new(&format!("http://{address}"), "test-model", limits);
    let provider =
        OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");
    let started = Instant::now();
    let mut sink = RecordingSink::default();
    let error = provider
        .stream(sample_request(), &mut sink, CancelToken::new())
        .await
        .expect_err("nothing is listening");
    let elapsed = started.elapsed();
    let class = error.class;
    assert_eq!(
        class,
        ProviderErrorClass::Transport,
        "a refused connection is a transport fault, not a verdict on the request"
    );
    assert!(
        elapsed >= Duration::from_secs(3),
        "the three backoffs were waited, so it really was retried: {elapsed:?}"
    );
    // Four attempts pay four refused connects plus 500 ms + 1 s + 2 s of backoff;
    // a fifth attempt would need another connect and another 4 s and so land
    // outside this ceiling. That is the bound: the loop stops, it does not spiral.
    let ceiling = single * 5 + Duration::from_secs(5);
    assert!(
        elapsed < ceiling,
        "one refused connect costs {single:?} here, so four attempts fit in {ceiling:?}; \
         {elapsed:?} means the retries were not bounded"
    );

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
    tokio::spawn(async move {
        tokio::time::sleep(Duration::from_millis(300)).await;
        token.cancel("user_stop", "2026-01-01T00:00:00.000Z");
    });
    let error = run(&fixture, cancel)
        .await
        .expect_err("the turn was cancelled");
    assert_eq!(error.class, ProviderErrorClass::Cancelled);
    assert_eq!(
        fixture.requests(),
        1,
        "the retry that was waiting was never sent"
    );
    // Wait past the instant the retry would have landed, so "nothing was sent" is
    // observed rather than assumed.
    tokio::time::sleep(Duration::from_millis(1_200)).await;
    assert_eq!(
        fixture.requests(),
        1,
        "no request reached the endpoint after the cancellation"
    );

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
