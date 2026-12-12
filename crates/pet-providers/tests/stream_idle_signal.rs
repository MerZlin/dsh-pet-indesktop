//! The framing layer's liveness signal: only a valid chunk reaches `on_wire_event`.
//!
//! The loop's idle watchdog (`crates/pet-loop/src/idle.rs`) listens on this callback,
//! so what reaches it decides whether the watchdog can tell a slow stream from a
//! stuck one. These cases drive a real `127.0.0.1` endpoint whose SSE body carries
//! every legal keep-alive spelling, so "a heartbeat does not count" is observed on
//! the wire rather than asserted against the framer alone.

use pet_kernel::cancel::CancelToken;
use pet_kernel::ports::{ChatMessage, ModelLimits, Provider, ProviderRequest, RecordingSink, Role};
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

/// Serves one fixed SSE body per accepted connection, then closes.
struct Fixture {
    base_url: String,
}

impl Fixture {
    async fn start(body: String) -> Fixture {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        tokio::spawn(async move {
            while let Ok((mut stream, _)) = listener.accept().await {
                let response = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                tokio::spawn(async move {
                    let mut chunk = [0u8; 1_024];
                    // Read the request head before answering; the body is ignored.
                    let mut buffer = Vec::new();
                    loop {
                        match stream.read(&mut chunk).await {
                            Ok(0) | Err(_) => return,
                            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
                        }
                        if buffer.windows(4).any(|w| w == b"\r\n\r\n") {
                            break;
                        }
                        if buffer.len() > 64 * 1_024 {
                            return;
                        }
                    }
                    let _ = stream.write_all(response.as_bytes()).await;
                    let _ = stream.flush().await;
                    let _ = stream.shutdown().await;
                });
            }
        });
        Fixture {
            base_url: format!("http://{address}"),
        }
    }

    fn provider(&self) -> OpenAiCompatProvider {
        let limits = ModelLimits::declared(131_072, 8_192).expect("declared limits");
        let config = OpenAiCompatConfig::new(&self.base_url, "test-model", limits);
        OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider")
    }
}

fn request() -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".to_string(),
        provider_id: "openai-compatible:test".to_string(),
        model_id: "test-model".to_string(),
        messages: vec![ChatMessage::new(Role::User, "say something")],
        tools: Vec::new(),
        max_tokens: 256,
        reasoning_enabled: true,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

/// A stream made almost entirely of keep-alives — comment heartbeats, blank
/// lines, named fields — with exactly two real payloads in it. The watchdog's
/// whole definition is that the heartbeats do not move the clock.
#[tokio::test]
async fn keep_alives_do_not_count_as_valid_chunks() {
    let body = concat!(
        ": heartbeat\n\n",
        "\n",
        "event: message_start\n\n",
        "id: 3\n\n",
        "retry: 500\n\n",
        "data: {\"choices\": [{\"delta\": {\"content\": \"hello\"}}]}\n\n",
        ": heartbeat\n\n",
        "data: {\"choices\": [{\"delta\": {}, \"finish_reason\": \"stop\"}]}\n\n",
        "data: [DONE]\n\n",
    );
    let fixture = Fixture::start(body.to_string()).await;
    let mut sink = RecordingSink::default();
    let outcome = fixture
        .provider()
        .stream(request(), &mut sink, CancelToken::new())
        .await
        .expect("the stream completes");
    assert_eq!(outcome.text, "hello");
    // Two payloads dispatched; seven keep-alive lines did not ping. The
    // terminator does not ping either: after it there is nothing left to watch.
    assert_eq!(
        sink.wire_events, 2,
        "only complete event payloads are valid chunks"
    );
    // The delta channel is unaffected: the sink heard the text exactly once.
    assert_eq!(sink.text, "hello");
}

/// A stream that heartbeats forever and never says anything looks, at the
/// transport layer, perfectly healthy — and at the watchdog's layer, perfectly
/// silent. The two facts must stay separate: this body pings **zero** times,
/// which is what lets the loop treat it as the stuck connection it is.
#[tokio::test]
async fn a_heartbeat_only_stream_reports_no_valid_chunks() {
    let body = ": still here\n\n: still here\n\n: still here\n\ndata: [DONE]\n\n";
    let fixture = Fixture::start(body.to_string()).await;
    let mut sink = RecordingSink::default();
    // The stream ends at [DONE] without content — how the adapter files *that*
    // is the truncation path's business (H0-A08), covered in
    // `stream_termination.rs`. What matters here is the count.
    let _ = fixture
        .provider()
        .stream(request(), &mut sink, CancelToken::new())
        .await;
    assert_eq!(sink.wire_events, 0, "heartbeats are not the model talking");
    assert_eq!(sink.text, "");
}

/// The signal also fires for payloads that produce no delta at all: a frame
/// the accumulator ignores is still the endpoint answering, and a watchdog
/// that only listened to deltas would misread it as silence.
#[tokio::test]
async fn a_payload_without_a_delta_still_counts() {
    let body = concat!(
        // A role-only frame: valid SSE, no text, no reasoning, no usage.
        "data: {\"choices\": [{\"delta\": {\"role\": \"assistant\"}}]}\n\n",
        "data: {\"choices\": [{\"delta\": {\"content\": \"hi\"}}]}\n\n",
        "data: [DONE]\n\n",
    );
    let fixture = Fixture::start(body.to_string()).await;
    let mut sink = RecordingSink::default();
    let _ = fixture
        .provider()
        .stream(request(), &mut sink, CancelToken::new())
        .await;
    assert_eq!(sink.text, "hi");
    assert_eq!(
        sink.wire_events, 2,
        "the role frame pinged once even though it carried no delta"
    );
}
