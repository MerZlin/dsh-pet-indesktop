//! What one attempt costs when it is cancelled, and what a failure carries back.
//!
//! Three things were wrong with the attempt boundary (H0-A11/A19/A20):
//!
//! * cancellation only raced the *retry sleep* and the *success* body stream. Waiting
//!   for the response headers, and reading the body of an error response, had no race
//!   at all — so a stopped turn could sit on a request for the full configured timeout
//!   (120 s) with nothing to cancel it. Here the endpoint accepts the connection and
//!   then says nothing, which is the shape that used to hang;
//! * the error body was read with `response.bytes()` — every byte, however many — and
//!   only the *rendering* was capped at 4 KiB. A 200 MB error page cost 200 MB of
//!   memory before the snippet was taken. The fixture here dribbles out 8 MiB and the
//!   assertion is the one that matters: the client hangs up instead of draining it;
//! * on failure the error said neither which stage failed nor what usage had already
//!   arrived, so every non-cancelled failure was recorded as "HTTP error, no body".
//!
//! Every case runs against a real `127.0.0.1` endpoint. Times are asserted only where
//! a *wait* is the defect: the fixture stalls, and the test fails if the client waits.

use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use pet_kernel::cancel::CancelToken;
use pet_kernel::ports::{
    ChatMessage, ModelLimits, Provider, ProviderError, ProviderErrorClass, ProviderOutcome,
    ProviderRequest, RecordingSink, Role,
};
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

/// How the fixture answers one connection.
#[derive(Clone, Copy)]
enum Answer {
    /// Accept, read the request, then never write a byte: the client is waiting for
    /// the response headers.
    Silent,
    /// `400` and its headers, then no body: the client is waiting inside the error
    /// response's body.
    HeadersThenNothing,
    /// `400` with a declared 8 MiB body, delivered in pieces.
    HugeErrorBody,
    /// A `200` SSE stream that reports usage and then ends without `[DONE]`.
    UsageThenDrop,
}

/// The stalled answers stay open this long, which is far past every timeout the test
/// asserts on. The task is dropped with the runtime when the test ends.
const STALL: Duration = Duration::from_secs(60);

struct Fixture {
    base_url: String,
    requests: Arc<AtomicUsize>,
    written: Arc<AtomicUsize>,
    client_hung_up: Arc<AtomicBool>,
    body_bytes: usize,
}

impl Fixture {
    async fn start(answer: Answer, body_bytes: usize) -> Fixture {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let requests = Arc::new(AtomicUsize::new(0));
        let written = Arc::new(AtomicUsize::new(0));
        let client_hung_up = Arc::new(AtomicBool::new(false));
        let counter = Arc::clone(&requests);
        let progress = Arc::clone(&written);
        let hung = Arc::clone(&client_hung_up);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                counter.fetch_add(1, Ordering::SeqCst);
                tokio::spawn(serve(
                    stream,
                    answer,
                    body_bytes,
                    Arc::clone(&progress),
                    Arc::clone(&hung),
                ));
            }
        });
        Fixture {
            base_url: format!("http://{address}"),
            requests,
            written,
            client_hung_up,
            body_bytes,
        }
    }

    fn requests(&self) -> usize {
        self.requests.load(Ordering::SeqCst)
    }

    /// A provider with a *short* request timeout, so a missing cancel race shows up as
    /// a five-second wait instead of a two-minute one.
    fn provider(&self, timeout_ms: u64) -> OpenAiCompatProvider {
        let limits = ModelLimits::declared(131_072, 8_192).expect("declared limits");
        let mut config = OpenAiCompatConfig::new(&self.base_url, "test-model", limits);
        config.request_timeout_ms = timeout_ms;
        OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider")
    }

    /// Whether the endpoint could not finish sending because the client went away.
    ///
    /// Waited for, not slept on: the fact arrives on its own once the client stops
    /// reading and the socket buffers are full.
    async fn wait_for_hang_up(&self) -> bool {
        for _ in 0..300 {
            if self.client_hung_up.load(Ordering::SeqCst)
                || self.written.load(Ordering::SeqCst) < self.body_bytes
            {
                return true;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        false
    }
}

async fn serve(
    mut stream: TcpStream,
    answer: Answer,
    body_bytes: usize,
    written: Arc<AtomicUsize>,
    hung_up: Arc<AtomicBool>,
) {
    // Read the request before answering, so the client is never reset mid-send.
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
    match answer {
        Answer::Silent => {
            tokio::time::sleep(STALL).await;
        }
        Answer::HeadersThenNothing => {
            let _ = stream
                .write_all(
                    b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\n\
Content-Length: 40\r\nConnection: close\r\n\r\n",
                )
                .await;
            let _ = stream.flush().await;
            tokio::time::sleep(STALL).await;
        }
        Answer::HugeErrorBody => {
            let head = format!(
                "HTTP/1.1 400 Bad Request\r\nContent-Type: text/plain\r\n\
Content-Length: {body_bytes}\r\nConnection: close\r\n\r\n"
            );
            if stream.write_all(head.as_bytes()).await.is_err() {
                return;
            }
            let piece = vec![b'e'; 16 * 1_024];
            for _ in 0..body_bytes.div_ceil(piece.len()) {
                if stream.write_all(&piece).await.is_err() {
                    hung_up.store(true, Ordering::SeqCst);
                    return;
                }
                written.fetch_add(piece.len(), Ordering::SeqCst);
            }
            let _ = stream.flush().await;
        }
        Answer::UsageThenDrop => {
            let body = "data: {\"choices\":[{\"delta\":{\"content\":\"partial\"}}]}\n\n\
data: {\"choices\":[],\"usage\":{\"prompt_tokens\":11,\"completion_tokens\":3}}\n\n";
            let head = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
Content-Length: {}\r\nConnection: close\r\n\r\n",
                body.len()
            );
            let _ = stream.write_all(head.as_bytes()).await;
            let _ = stream.write_all(body.as_bytes()).await;
            let _ = stream.flush().await;
            let _ = stream.shutdown().await;
        }
    }
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

fn request() -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".to_string(),
        provider_id: "openai-compatible:test".to_string(),
        model_id: "test-model".to_string(),
        messages: vec![ChatMessage::new(Role::User, "go")],
        tools: vec![],
        max_tokens: 256,
        reasoning_enabled: true,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

/// Cancels the token a little after the attempt starts, and reports how long the
/// attempt took to give up.
async fn stream_cancelled_after(
    provider: &OpenAiCompatProvider,
    after: Duration,
) -> (
    Result<ProviderOutcome, ProviderError>,
    RecordingSink,
    Duration,
) {
    let cancel = CancelToken::new();
    let trigger = {
        let cancel = cancel.clone();
        tokio::spawn(async move {
            tokio::time::sleep(after).await;
            cancel.cancel("user_stop", "2026-11-15T00:00:00.000Z");
        })
    };
    let mut sink = RecordingSink::default();
    let started = Instant::now();
    let outcome = provider.stream(request(), &mut sink, cancel).await;
    let elapsed = started.elapsed();
    trigger.abort();
    (outcome, sink, elapsed)
}

// -- A11: the attempt is cancelled, not merely abandoned ------------------

#[tokio::test]
async fn a_cancelled_attempt_does_not_wait_for_the_response_headers() {
    // The endpoint accepted the request and will not answer for a minute. A stopped
    // turn must not sit here until the request timeout: the answer is already
    // irrelevant, and the socket is ours to drop.
    let fixture = Fixture::start(Answer::Silent, 0).await;
    let provider = fixture.provider(5_000);

    let (outcome, _sink, elapsed) =
        stream_cancelled_after(&provider, Duration::from_millis(150)).await;

    let error = outcome.expect_err("a cancelled attempt has no answer");
    assert_eq!(
        error.class,
        ProviderErrorClass::Cancelled,
        "cancellation is its own class, not a transport failure: {error:?}"
    );
    assert!(
        elapsed < Duration::from_millis(1_500),
        "cancel has to drop the attempt instead of waiting for the {} ms request \
         timeout (waited {} ms)",
        5_000,
        elapsed.as_millis()
    );
    assert_eq!(fixture.requests(), 1, "and nothing is asked for again");
}

#[tokio::test]
async fn a_cancelled_attempt_does_not_wait_for_the_error_body() {
    // The other half: the status line arrived (`400`), the body did not. Reading the
    // endpoint's diagnosis is not more important than the cancellation.
    let fixture = Fixture::start(Answer::HeadersThenNothing, 0).await;
    let provider = fixture.provider(5_000);

    let (outcome, _sink, elapsed) =
        stream_cancelled_after(&provider, Duration::from_millis(150)).await;

    let error = outcome.expect_err("a cancelled attempt has no verdict");
    assert_eq!(
        error.class,
        ProviderErrorClass::Cancelled,
        "a status line that arrived does not outlive the cancellation: {error:?}"
    );
    assert!(
        elapsed < Duration::from_millis(1_500),
        "the error body is not read to completion after a cancel (waited {} ms)",
        elapsed.as_millis()
    );
}

// -- A19: the error body is read up to a bound, then dropped ---------------

#[tokio::test]
async fn an_error_body_is_read_up_to_a_bound_and_the_connection_is_dropped() {
    // 8 MiB of error page. The snippet that reaches a user is 4 KiB at most, so the
    // other 8 MiB minus a page is nothing but memory. The endpoint has to see the
    // client leave, which is the observable half of "stopped reading".
    let body_bytes = 8 * 1_024 * 1_024;
    let fixture = Fixture::start(Answer::HugeErrorBody, body_bytes).await;
    let provider = fixture.provider(30_000);

    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request(), &mut sink, CancelToken::new())
        .await;

    let error = outcome.expect_err("a 400 is not an answer");
    assert_eq!(
        error.class,
        ProviderErrorClass::RequestRejected,
        "the status still decides the class: {error:?}"
    );
    assert!(
        fixture.wait_for_hang_up().await,
        "the client stops reading at the bound instead of draining {body_bytes} bytes \
         (wrote {})",
        fixture.written.load(Ordering::SeqCst)
    );
    assert!(
        error.message.to_lowercase().contains("truncat"),
        "the fact that the body was cut is stated, not implied: {error:?}"
    );
}

#[tokio::test]
async fn a_short_error_body_still_reaches_the_message() {
    // The control: a small error body is read whole and quoted, exactly as before.
    let fixture = Fixture::start(Answer::HugeErrorBody, 120).await;
    let provider = fixture.provider(30_000);

    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request(), &mut sink, CancelToken::new())
        .await;
    let error = outcome.expect_err("a 400 is not an answer");
    assert!(
        error.message.contains("eeee"),
        "the endpoint's own words are still quoted: {error:?}"
    );
    assert!(
        !error.message.to_lowercase().contains("truncat"),
        "and a body that fitted is not reported as cut: {error:?}"
    );
}

// -- A20: a failure says which stage it failed in -------------------------

#[tokio::test]
async fn a_stream_failure_names_the_step_and_carries_the_usage_already_seen() {
    // The stream reported real usage and then died without its terminator. The usage
    // that did arrive is a fact this attempt obtained; a failure that drops it turns a
    // measured request into "http error, no body".
    let fixture = Fixture::start(Answer::UsageThenDrop, 0).await;
    let provider = fixture.provider(30_000);

    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request(), &mut sink, CancelToken::new())
        .await;

    let error = outcome.expect_err("a body without its terminator is not an answer");
    assert_eq!(
        error.class,
        ProviderErrorClass::Transport,
        "an ended body is a transport truncation: {error:?}"
    );
    assert!(
        sink.usage.is_measured(),
        "the usage that did arrive still reaches the sink: {:?}",
        sink.usage
    );
    assert!(
        error.message.starts_with("stream stage"),
        "the failure names the stage it failed in, so it cannot be filed as a \
         body-less HTTP error: {error:?}"
    );
    assert!(
        error.message.contains("11") && error.message.contains("3"),
        "the observed usage travels with the failure: {error:?}"
    );
}

#[tokio::test]
async fn a_send_failure_names_the_stage_it_never_got_past() {
    // Nothing is listening: the request never got a status line, so this is not an
    // HTTP error with an empty body.
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let address = listener.local_addr().expect("address");
    drop(listener);
    let limits = ModelLimits::declared(131_072, 8_192).expect("declared limits");
    let config = OpenAiCompatConfig::new(&format!("http://{address}"), "test-model", limits);
    let provider =
        OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider");

    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request(), &mut sink, CancelToken::new())
        .await;

    let error = outcome.expect_err("a refused connection is not an answer");
    assert!(
        error.message.starts_with("header stage"),
        "the failure says it never got past the headers: {error:?}"
    );
}

#[tokio::test]
async fn an_http_verdict_names_the_status_stage() {
    // A 400 that arrives with a readable body is a verdict on the request. It is filed
    // under the stage the transport actually reached, not under "no body".
    let fixture = Fixture::start(Answer::HugeErrorBody, 120).await;
    let provider = fixture.provider(30_000);

    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request(), &mut sink, CancelToken::new())
        .await;
    let error = outcome.expect_err("a 400 is not an answer");
    assert!(
        error.message.starts_with("header stage"),
        "the status line is what this attempt got: {error:?}"
    );
    assert!(
        error.message.contains("400"),
        "and the status is still stated: {error:?}"
    );
}
