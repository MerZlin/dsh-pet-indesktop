//! The two numbers that bound what a provider stream may cost this process.
//!
//! `pending` in the SSE reader is a `Vec<u8>` that grows with whatever the endpoint
//! sends. Before D4.5-A7 it had no ceiling at all: an endpoint that never sends a
//! newline — a stuck proxy, a hostile gateway, a bug that drops `\n` — made the
//! harness buffer until the machine ran out of memory. That is the one place where an
//! **external** input decides how much memory this process uses.
//!
//! The bounds are two, because they answer two different questions:
//!
//! * one **line** (`maxStreamLineBytes`): a single SSE frame that never ends. The
//!   reader accumulates before it can parse, so the line is the unit it can refuse.
//!   Generous on purpose — one frame may legitimately carry a whole file body in a
//!   tool-call argument;
//! * one **response** (`maxStreamBytes`): the bytes the whole answer costs, however
//!   they are sliced. A stream that keeps talking forever must stop even if every
//!   line is short.
//!
//! What must happen when one is hit, and what these tests pin: a **protocol failure**
//! (not a truncation, not a timeout), the connection closed, an actionable diagnosis
//! naming the bound and the bytes seen, and **zero tool dispatch** — a call whose
//! stream was cut off is not a call to run.

use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;

use pet_kernel::cancel::CancelToken;
use pet_kernel::ports::{
    ChatMessage, ModelLimits, Provider, ProviderErrorClass, ProviderOutcome, ProviderRequest,
    RecordingSink, Role,
};
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use serde_json::json;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

/// A loopback endpoint that writes `body` in chunks and records whether the client
/// hung up before it finished.
///
/// The hang-up is the observable half of "close the connection": a client that stops
/// reading leaves the server's `write_all` failing once the socket buffers fill, which
/// is what a real endpoint would see.
struct Fixture {
    base_url: String,
    requests: Arc<AtomicUsize>,
    client_hung_up: Arc<AtomicBool>,
    written: Arc<AtomicUsize>,
    body_bytes: usize,
}

impl Fixture {
    async fn start(body: Vec<u8>) -> Fixture {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let requests = Arc::new(AtomicUsize::new(0));
        let client_hung_up = Arc::new(AtomicBool::new(false));
        let written = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&requests);
        let hung = Arc::clone(&client_hung_up);
        let progress = Arc::clone(&written);
        let body_bytes = body.len();
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                counter.fetch_add(1, Ordering::SeqCst);
                tokio::spawn(serve(
                    stream,
                    body.clone(),
                    Arc::clone(&hung),
                    Arc::clone(&progress),
                ));
            }
        });
        Fixture {
            base_url: format!("http://{address}"),
            requests,
            client_hung_up,
            written,
            body_bytes,
        }
    }

    fn requests(&self) -> usize {
        self.requests.load(Ordering::SeqCst)
    }

    /// Whether the endpoint could not send the whole response because the client went
    /// away.
    ///
    /// Two ways to observe it, because the socket may already have accepted the tail:
    /// the write failed, or the last piece never left. Waited for, not slept on — the
    /// fact is real and arrives on its own.
    async fn wait_for_hang_up(&self) -> bool {
        for _ in 0..200 {
            if self.client_hung_up.load(Ordering::SeqCst)
                || self.written.load(Ordering::SeqCst) < self.body_bytes
            {
                return true;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
        false
    }

    /// A provider whose two stream bounds are small enough that a test can reach them
    /// without a gigabyte of fixture data.
    fn provider(&self, line: u64, total: u64) -> OpenAiCompatProvider {
        let limits = ModelLimits::declared(131_072, 8_192).expect("declared limits");
        let mut config = OpenAiCompatConfig::new(&self.base_url, "test-model", limits);
        config.max_stream_line_bytes = line;
        config.max_stream_bytes = total;
        OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider")
    }
}

async fn serve(
    mut stream: TcpStream,
    body: Vec<u8>,
    hung_up: Arc<AtomicBool>,
    written: Arc<AtomicUsize>,
) {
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
    let response = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\
         Connection: close\r\n\r\n",
        body.len()
    );
    if stream.write_all(response.as_bytes()).await.is_err() {
        return;
    }
    // In pieces: a single `write_all` of a large body would buffer server-side and
    // hide the client's hang-up behind kernel buffers.
    for piece in body.chunks(16 * 1_024) {
        if stream.write_all(piece).await.is_err() {
            hung_up.store(true, Ordering::SeqCst);
            return;
        }
        written.fetch_add(piece.len(), Ordering::SeqCst);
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
        messages: vec![ChatMessage::new(Role::User, "hi")],
        tools: vec![],
        max_tokens: 256,
        reasoning_enabled: true,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

async fn stream(
    provider: &OpenAiCompatProvider,
) -> (
    Result<ProviderOutcome, pet_kernel::ports::ProviderError>,
    RecordingSink,
) {
    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request(), &mut sink, CancelToken::new())
        .await;
    (outcome, sink)
}

fn assert_bound_failure(error: &pet_kernel::ports::ProviderError) {
    assert_eq!(
        error.class,
        ProviderErrorClass::Protocol,
        "an endpoint that overruns a declared bound is a protocol failure, not a \
         truncation and not a timeout: {error:?}"
    );
    let message = error.message.to_lowercase();
    assert!(
        message.contains("sse") || message.contains("stream"),
        "the diagnosis has to name what it was reading: {error:?}"
    );
    assert!(
        message.contains("byte"),
        "the diagnosis has to name the unit it counted: {error:?}"
    );
    assert!(
        !message.contains("sk-test"),
        "the diagnosis carries no credential: {error:?}"
    );
    assert!(
        !message.trim().is_empty() && message.len() < 1024,
        "the diagnosis stays bounded: {error:?}"
    );
}

// -- 1. a line that never ends --------------------------------------------

/// A frame that never ends is refused at the accumulation point, before it can grow
/// past the bound, and the client stops reading (which is what closes the connection).
#[tokio::test]
async fn a_line_that_never_ends_fails_at_the_line_bound_and_hangs_up() {
    let mut body = b"data: {\"choices\":[{\"delta\":{\"content\":\"".to_vec();
    // Far past the bound, and with no newline anywhere in it. Four mebibytes is also
    // past what the socket buffers can swallow, which is what makes the endpoint's own
    // write fail and the hang-up observable.
    body.extend(std::iter::repeat_n(b'a', 8 * 1_024 * 1_024));
    let fixture = Fixture::start(body).await;
    let provider = fixture.provider(64 * 1024, 8 * 1024 * 1024);

    let (outcome, sink) = stream(&provider).await;
    let error = outcome.expect_err("a frame that never ends is not an answer");
    assert_bound_failure(&error);
    assert!(
        sink.tool_calls.is_empty(),
        "no tool call may be reported from a stream that was refused: {:?}",
        sink.tool_calls
    );
    assert_eq!(
        fixture.requests(),
        1,
        "a bound that fired is not a reason to ask again"
    );
    assert!(
        fixture.wait_for_hang_up().await,
        "the refused stream's connection is closed, not drained: the endpoint has to \
         see the client go away (written {} of {})",
        fixture.written.load(Ordering::SeqCst),
        fixture.body_bytes
    );
}

// -- 2. a stream that keeps talking ---------------------------------------

/// Every line is short and well-formed; the *total* is what overruns. A stream that
/// keeps talking forever has to stop even when nothing in it is malformed.
#[tokio::test]
async fn a_stream_past_the_total_bound_fails_and_hangs_up() {
    let mut body = Vec::new();
    for index in 0..65_536 {
        let line = format!(
            "data: {}\n\n",
            json!({"choices": [{"delta": {"content": format!("piece {index} ")}}]})
        );
        body.extend_from_slice(line.as_bytes());
    }
    // Tens of thousands of small frames: the bound says stop after the first few, and
    // the endpoint is still writing when the client goes away.
    let fixture = Fixture::start(body).await;
    let provider = fixture.provider(1024 * 1024, 512);

    let (outcome, sink) = stream(&provider).await;
    assert_bound_failure(&outcome.expect_err("a stream past its byte bound is refused"));
    assert!(sink.tool_calls.is_empty());
    assert_eq!(fixture.requests(), 1);
    assert!(
        fixture.wait_for_hang_up().await,
        "the connection is closed, not drained (written {} of {})",
        fixture.written.load(Ordering::SeqCst),
        fixture.body_bytes
    );
}

// -- 3. the bounds do not touch an answer that fits ------------------------

/// The retention case: a normal answer — text, a tool call and the terminator — is
/// well under both bounds and must arrive exactly as before.
#[tokio::test]
async fn an_answer_inside_the_bounds_is_untouched() {
    let body = [
        r#"data: {"choices":[{"delta":{"content":"ok"}}]}"#.to_string(),
        r#"data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"fs_read","arguments":"{\"path\":\"a\"}"}}]}}]}"#.to_string(),
        r#"data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}"#.to_string(),
        "data: [DONE]".to_string(),
    ]
    .join("\n\n")
        + "\n\n";
    let fixture = Fixture::start(body.into_bytes()).await;
    let provider = fixture.provider(1024 * 1024, 1024 * 1024);

    let (outcome, sink) = stream(&provider).await;
    let outcome = outcome.expect("an answer inside the bounds is an answer");
    assert_eq!(outcome.text, "ok");
    assert_eq!(outcome.tool_calls.len(), 1, "the call is still dispatched");
    assert_eq!(sink.tool_calls.len(), 1);
    assert!(!fixture.client_hung_up.load(Ordering::SeqCst));
}

// -- 4. the defaults are stated, not implied ------------------------------

/// The production bounds are part of the adapter's contract, so they are asserted
/// rather than left to whatever the constructor happens to hold.
#[tokio::test]
async fn the_default_bounds_are_the_documented_ones() {
    let limits = ModelLimits::declared(131_072, 8_192).expect("declared limits");
    let config = OpenAiCompatConfig::new("http://127.0.0.1:1", "test-model", limits);
    assert_eq!(
        config.max_stream_line_bytes,
        8 * 1024 * 1024,
        "one SSE line: 8 MiB (a frame may carry a whole file body in a tool argument)"
    );
    assert_eq!(
        config.max_stream_bytes,
        64 * 1024 * 1024,
        "one response: 64 MiB (a quarter of a million tokens of answer text)"
    );
}

// -- 5. the bound is what refuses it, not something else ------------------

/// The control for test 1: the same eight mebibytes with the line bound effectively
/// infinite.
///
/// Nothing refuses it. The reader buffers the whole unterminated frame and only
/// complains at end-of-body, and the complaint is a *truncation* — which is exactly the
/// behaviour the bound exists to replace: unbounded accumulation, ending in a diagnosis
/// that says "the answer was cut off" rather than "this endpoint never framed its
/// stream".
#[tokio::test]
async fn without_the_line_bound_the_same_body_is_buffered_to_the_end() {
    let mut body = b"data: {\"choices\":[{\"delta\":{\"content\":\"".to_vec();
    body.extend(std::iter::repeat_n(b'a', 8 * 1_024 * 1_024));
    let fixture = Fixture::start(body).await;
    let provider = fixture.provider(u64::MAX, u64::MAX);

    let (outcome, sink) = stream(&provider).await;
    let error = outcome.expect_err("a frame that never ends is still not an answer");
    assert_eq!(
        error.class,
        ProviderErrorClass::Transport,
        "without the bound the only thing left is the end of the body: {error:?}"
    );
    assert!(
        !error.message.contains("maxStreamLineBytes"),
        "the bound is what makes it a protocol refusal: {error:?}"
    );
    assert!(sink.tool_calls.is_empty());
}
