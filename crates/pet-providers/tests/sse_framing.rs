//! SSE framing: what a *frame* is, and where the line bound applies.
//!
//! Two mistakes were pinned here (H0-A21):
//!
//! * the line bound was checked against everything that had accumulated since the
//!   last read, *before* the buffer was split into lines. Hundreds of short, legal
//!   frames delivered in one TCP read therefore added up to "one line with no line
//!   break" and the response was refused — a refusal the endpoint never earned.
//!   The bound belongs to the unterminated **tail** (and to one event's accumulated
//!   payload), not to a batch of complete frames.
//! * an event whose payload spans several `data:` lines was parsed line by line, so
//!   each fragment failed as "not JSON" and the event was dropped. Legal SSE, and
//!   what a gateway that rewraps long frames actually sends.
//!
//! The equivalence case is the real contract: **how the bytes were sliced must not
//! change the answer**.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

use pet_kernel::cancel::CancelToken;
use pet_kernel::ports::{
    ChatMessage, FinishReason, ModelLimits, Provider, ProviderError, ProviderErrorClass,
    ProviderOutcome, ProviderRequest, RecordingSink, Role,
};
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use serde_json::json;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

struct Fixture {
    base_url: String,
    requests: Arc<AtomicUsize>,
}

impl Fixture {
    /// Serves `body` in pieces of `piece` bytes (all of it when `piece` is 0).
    async fn start(body: String, piece: usize) -> Fixture {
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
                let response = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                tokio::spawn(serve(stream, response.into_bytes(), piece));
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

    fn provider(&self, line: u64, total: u64) -> OpenAiCompatProvider {
        let limits = ModelLimits::declared(131_072, 8_192).expect("declared limits");
        let mut config = OpenAiCompatConfig::new(&self.base_url, "test-model", limits);
        config.max_stream_line_bytes = line;
        config.max_stream_bytes = total;
        OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider")
    }
}

async fn serve(mut stream: TcpStream, response: Vec<u8>, piece: usize) {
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
    let piece = if piece == 0 { response.len() } else { piece };
    for slice in response.chunks(piece.max(1)) {
        if stream.write_all(slice).await.is_err() {
            return;
        }
        // Yield so a small-piece stream really arrives as small reads: the point of
        // this fixture is *where the boundaries fall*, not throughput.
        tokio::task::yield_now().await;
    }
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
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

async fn stream(
    provider: &OpenAiCompatProvider,
) -> (Result<ProviderOutcome, ProviderError>, RecordingSink) {
    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request(), &mut sink, CancelToken::new())
        .await;
    (outcome, sink)
}

/// A stream of many short, well-formed frames plus the terminator.
fn many_short_frames(count: usize) -> (String, String) {
    let mut body = String::new();
    let mut expected = String::new();
    for index in 0..count {
        let piece = format!("p{index} ");
        expected.push_str(&piece);
        body.push_str(&format!(
            "data: {}\n\n",
            json!({"choices": [{"delta": {"content": piece}}]})
        ));
    }
    body.push_str("data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n");
    body.push_str("data: [DONE]\n\n");
    (body, expected)
}

// -- 1. the bound belongs to the unterminated tail -------------------------

#[tokio::test]
async fn many_short_frames_in_one_read_do_not_trip_the_line_bound() {
    // ~5700 frames of ~45 bytes each, well past the 4 KiB line bound when they arrive
    // in one TCP read — which, on loopback, they do. Every individual frame is far
    // below the bound, so refusing this answer was the bound measuring the wrong thing.
    let (body, expected) = many_short_frames(5_700);
    assert!(body.len() > 200 * 1_024, "the fixture is large enough");
    let fixture = Fixture::start(body, 0).await;
    let provider = fixture.provider(4 * 1_024, 8 * 1_024 * 1_024);

    let (outcome, _sink) = stream(&provider).await;
    let outcome = outcome.expect("short frames inside the bound are legal frames");
    assert_eq!(outcome.text, expected);
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
    assert_eq!(fixture.requests(), 1);
}

#[tokio::test]
async fn the_same_stream_sliced_differently_yields_the_same_answer() {
    // The contract in one test: chunk boundaries are a transport detail. The bytes are
    // identical; only the slicing changes (one read, and 13-byte pieces that cut
    // frames, escapes and the newlines themselves in arbitrary places).
    let (body, expected) = many_short_frames(1_200);
    let whole = Fixture::start(body.clone(), 0).await;
    let sliced = Fixture::start(body, 13).await;

    let (from_whole, whole_sink) = stream(&whole.provider(4 * 1_024, 8 * 1_024 * 1_024)).await;
    let (from_sliced, sliced_sink) = stream(&sliced.provider(4 * 1_024, 8 * 1_024 * 1_024)).await;

    let from_whole = from_whole.expect("one read is a legal slicing");
    let from_sliced = from_sliced.expect("13-byte pieces are a legal slicing, too");
    assert_eq!(from_whole.text, expected);
    assert_eq!(
        from_whole.text, from_sliced.text,
        "the answer must not depend on where the chunks broke"
    );
    assert_eq!(from_whole.finish_reason, from_sliced.finish_reason);
    assert_eq!(whole_sink.text, sliced_sink.text);
}

// -- 2. an event may span several data lines -------------------------------

#[tokio::test]
async fn an_event_split_across_several_data_lines_is_one_frame() {
    // Legal SSE: the payload is the `data:` values joined with a newline, dispatched
    // by the blank line. Read line-by-line each fragment is "not JSON", so the whole
    // event used to be dropped in silence.
    let body = format!(
        "data: {{\"choices\":\ndata: [{{\"delta\":{{\"content\":\"joined\"}}}}]}}\n\n{}",
        "data: [DONE]\n\n"
    );
    let fixture = Fixture::start(body, 0).await;
    let provider = fixture.provider(8 * 1024 * 1024, 8 * 1024 * 1024);

    let (outcome, sink) = stream(&provider).await;
    let outcome = outcome.expect("a multi-line event is still an event");
    assert_eq!(outcome.text, "joined");
    assert_eq!(sink.text, "joined");
}

#[tokio::test]
async fn a_multi_line_event_is_read_the_same_way_when_it_is_sliced() {
    // Same event, delivered in 5-byte pieces: the framing is the wire's, not the
    // read's.
    let body = format!(
        "data: {{\"choices\":\ndata: [{{\"delta\":{{\"content\":\"joined\"}}}}]}}\n\n{}",
        "data: [DONE]\n\n"
    );
    let fixture = Fixture::start(body, 5).await;
    let provider = fixture.provider(8 * 1024 * 1024, 8 * 1024 * 1024);

    let (outcome, _sink) = stream(&provider).await;
    assert_eq!(
        outcome
            .expect("a sliced multi-line event is still an event")
            .text,
        "joined"
    );
}

// -- 3. the bound still refuses what it is for -----------------------------

#[tokio::test]
async fn an_event_that_never_completes_is_refused_at_the_bound() {
    // Four fragments of ~500 bytes: each line is far below the 1 KiB bound, the event
    // they are trying to build is not. This is the other half of the bound — the
    // accumulated payload of one unterminated event — and it has to cost a refusal
    // with its own diagnosis, not an unbounded buffer.
    let mut body = String::new();
    for _ in 0..4 {
        body.push_str("data: ");
        body.push_str(&"a".repeat(500));
        body.push('\n');
    }
    let fixture = Fixture::start(body, 0).await;
    let provider = fixture.provider(1_024, 8 * 1_024 * 1_024);

    let (outcome, sink) = stream(&provider).await;
    let error = outcome.expect_err("an event that never completes is not an answer");
    assert_eq!(
        error.class,
        ProviderErrorClass::Protocol,
        "the endpoint is not framing its stream: {error:?}"
    );
    let message = error.message.to_lowercase();
    assert!(
        message.contains("event"),
        "the diagnosis names the unit that overran — the event, not a line that had \
         already been split off: {error:?}"
    );
    assert!(
        message.contains("byte"),
        "and the unit it counted: {error:?}"
    );
    assert!(sink.tool_calls.is_empty());
}
