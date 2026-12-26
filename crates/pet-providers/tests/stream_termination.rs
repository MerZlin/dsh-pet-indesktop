//! Where a streamed answer stops being a "maybe": the SSE terminator.
//!
//! An HTTP body that ends at the transport layer says nothing about whether the
//! *message* ended. Only `data: [DONE]` does, and a turn that treats the former
//! as the latter reports a truncated answer as a complete one (and, worse, hands
//! a half-serialised tool call to the loop). These cases drive a real
//! `127.0.0.1` endpoint whose body is byte-for-byte what the wire would carry, so
//! the distinction is observed at the client instead of asserted on a helper both
//! sides of the check share.
//!
//! The contract being pinned (adapted from
//! `research/upstream/dsh/packages/llm/llm-pi-ai/src/stream.ts`):
//!
//! * `toStreamChunks` throws `STREAM_CLOSED` when the source ends without a
//!   terminal event, and `classifyPiAiError` files that wording under TRANSPORT.
//! * A completed tool call whose arguments do not parse is a `MALFORMED_RESPONSE`
//!   failure: no tool-call block, no dispatch, and an earlier parallel call is not
//!   dispatched either (`tests/completed-tool-arguments.spec.ts`). The adapter files it
//!   under its own `ProviderErrorClass::MalformedToolCall`, so the turn can tell it
//!   apart from a verdict on the request and answer it once, with a note
//!   (D4.5-PROTOCOL-RETRY).
//! * A `length` stop keeps `max-tokens` and its incomplete call is pruned instead
//!   of failing the turn (`stream.ts`, the `stopReason !== 'length'` guard).

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

use pet_kernel::cancel::CancelToken;
use pet_kernel::ports::{
    ChatMessage, ModelLimits, Provider, ProviderError, ProviderErrorClass, ProviderOutcome,
    ProviderRequest, RecordingSink, Role, ToolDeclaration,
};
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

/// What the fixture answers a `POST /chat/completions` with: a 200 SSE body,
/// verbatim, with `Content-Length` and a clean close afterwards.
///
/// The body is served exactly as given, so "ends without `[DONE]`" is the
/// transport's own honest end-of-response and not a simulated socket error.
struct Fixture {
    base_url: String,
    requests: Arc<AtomicUsize>,
}

impl Fixture {
    async fn start(body: String) -> Fixture {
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
                tokio::spawn(serve(stream, response.into_bytes()));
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

async fn serve(mut stream: TcpStream, response: Vec<u8>) {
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
    let _ = stream.write_all(&response).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

// -- wire spelling ---------------------------------------------------------

fn chunk(value: Value) -> String {
    format!("data: {value}\n\n")
}

const DONE: &str = "data: [DONE]\n\n";

fn text_delta(text: &str) -> String {
    chunk(json!({"choices": [{"delta": {"content": text}}]}))
}

fn finish(reason: &str) -> String {
    chunk(json!({"choices": [{"delta": {}, "finish_reason": reason}]}))
}

fn tool_name(index: u32, name: &str) -> String {
    chunk(json!({"choices": [{"delta": {"tool_calls": [
        {"index": index, "function": {"name": name, "arguments": ""}}
    ]}}]}))
}

fn tool_arguments(index: u32, fragment: &str) -> String {
    chunk(json!({"choices": [{"delta": {"tool_calls": [
        {"index": index, "function": {"arguments": fragment}}
    ]}}]}))
}

// -- the request -----------------------------------------------------------

fn tool(name: &str) -> ToolDeclaration {
    ToolDeclaration {
        name: name.to_string(),
        description: format!("{name} tool"),
        parameters: json!({"type": "object"}),
    }
}

/// A request that declares `fs.write`, so a streamed `fs_write` call has a
/// declared internal name to be mapped back to. An undeclared name is a refusal
/// path of its own and is covered in `openai.rs`'s unit tests.
fn request() -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".to_string(),
        provider_id: "openai-compatible:test".to_string(),
        model_id: "test-model".to_string(),
        messages: vec![ChatMessage::new(Role::User, "write the file")],
        tools: vec![tool("fs.write")],
        max_tokens: 256,
        reasoning_enabled: true,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

async fn stream(fixture: &Fixture) -> (Result<ProviderOutcome, ProviderError>, RecordingSink) {
    let provider = fixture.provider();
    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request(), &mut sink, CancelToken::new())
        .await;
    (outcome, sink)
}

fn assert_truncation_error(error: &ProviderError) {
    assert_eq!(
        error.class,
        ProviderErrorClass::Transport,
        "a body that ends without its terminator is a truncation, not an answer: {error:?}"
    );
    let message = error.message.to_lowercase();
    assert!(
        message.contains("done") || message.contains("terminator"),
        "the failure has to name what was missing: {error:?}"
    );
    assert!(
        !message.is_empty() && !message.contains("sk-test"),
        "the diagnosis is present and carries no credential: {error:?}"
    );
}

// -- 1. a text answer that ends without [DONE] -----------------------------

#[tokio::test]
async fn a_text_stream_that_ends_without_done_is_a_transport_failure() {
    // `finish_reason=stop` then a clean TCP close: at the transport layer this is
    // a complete HTTP response, which is exactly why it must not be read as a
    // complete *message*.
    let body = format!("{}{}", text_delta("ok"), finish("stop"));
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let error = outcome.expect_err("a stream without [DONE] is not a complete answer");
    assert_truncation_error(&error);
    assert_eq!(
        sink.text, "ok",
        "the deltas that did arrive are still real; the failure is about the end"
    );
    assert_eq!(
        sink.tool_calls.len(),
        0,
        "nothing was called, so nothing may be reported as called"
    );
    assert_eq!(
        fixture.requests(),
        1,
        "a stream that already reached the caller is not asked for again"
    );
}

#[tokio::test]
async fn a_stream_cut_in_the_middle_of_a_line_is_a_transport_failure() {
    // The body stops inside an SSE frame, so not even the last line is complete.
    let body = format!(
        "{}{}data: {{\"choices\":[{{\"delta\":{{\"cont",
        text_delta("ok"),
        finish("stop")
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    assert_truncation_error(&outcome.expect_err("a half line is not an answer"));
    assert_eq!(sink.text, "ok");
    assert_eq!(fixture.requests(), 1);
}

// -- 2. a tool call cut off before its terminator --------------------------

#[tokio::test]
async fn a_tool_call_cut_off_before_done_never_reaches_the_sink() {
    // The model streamed a name and an unclosed argument object, and the body
    // ended. There is no way to know whether the arguments were complete, so there
    // is no way to justify dispatching them.
    let body = format!(
        "{}{}{}",
        tool_name(0, "fs_write"),
        tool_arguments(0, "{\"path\":"),
        tool_arguments(0, "\"C:/work/a.txt\"")
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    assert_truncation_error(&outcome.expect_err("a truncated tool call is not an answer"));
    assert!(
        sink.tool_calls.is_empty(),
        "no tool callback may fire for a call the stream never finished: {:?}",
        sink.tool_calls
    );
    assert_eq!(fixture.requests(), 1);
}

// -- 3. a complete stream --------------------------------------------------

#[tokio::test]
async fn an_empty_body_is_not_an_empty_answer() {
    // The degenerate truncation: zero bytes and zero `[DONE]`. Nothing said a message
    // existed, so nothing may be reported as one — an empty answer is a claim about
    // the model, and this stream never made it.
    use pet_providers::transport::{with_retry_waiter, RetryWaiter};

    let fixture = Fixture::start(String::new()).await;
    let waiter = RetryWaiter::new(|_| Box::pin(std::future::ready(())));
    let (outcome, sink) = with_retry_waiter(waiter, stream(&fixture)).await;
    let error = outcome.expect_err("0 bytes is not an answer");
    assert_truncation_error(&error);
    let expected = if cfg!(feature = "retry") { 6 } else { 1 };
    assert_eq!(error.attempts, expected);
    assert_eq!(fixture.requests(), expected as usize);
    assert!(sink.text.is_empty() && sink.tool_calls.is_empty());
}

#[tokio::test]
async fn a_complete_stream_terminated_by_done_completes() {
    // The positive control for every case above: the same fixture, the same
    // adapter, one `[DONE]` more.
    let body = format!("{}{}{}", text_delta("ok"), finish("stop"), DONE);
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let outcome = outcome.expect("a terminated stream completes");
    assert_eq!(outcome.text, "ok");
    assert_eq!(outcome.finish_reason, pet_kernel::ports::FinishReason::Stop);
    assert_eq!(sink.text, "ok");
    assert!(outcome.tool_calls.is_empty());
    assert_eq!(fixture.requests(), 1);
}

#[tokio::test]
async fn a_complete_tool_call_terminated_by_done_is_dispatched() {
    // The other side of the same control: a *complete* call still reaches the
    // sink, so "no callback" above comes from the truncation and not from a dead
    // path.
    let body = format!(
        "{}{}{}{}{}",
        tool_name(0, "fs_write"),
        tool_arguments(0, "{\"path\":"),
        tool_arguments(0, "\"C:/work/a.txt\"}"),
        finish("tool_calls"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let outcome = outcome.expect("a complete tool call is a usable answer");
    assert_eq!(outcome.tool_calls.len(), 1);
    assert_eq!(outcome.tool_calls[0].tool_name, "fs.write");
    assert_eq!(outcome.tool_calls[0].arguments["path"], "C:/work/a.txt");
    assert_eq!(sink.tool_calls.len(), 1);
}

// -- 4. [DONE] without a finish reason ------------------------------------

#[tokio::test]
async fn a_terminator_alone_is_a_terminated_empty_answer() {
    // `[DONE]` and nothing else: the message existed and carried nothing. Whether an
    // empty answer is usable is the loop's decision (it refuses a text-less stop); the
    // adapter's job is only to tell a terminated stream from a truncated one.
    let fixture = Fixture::start(DONE.to_string()).await;
    let (outcome, _sink) = stream(&fixture).await;

    let outcome = outcome.expect("a terminated empty stream is not a truncation");
    assert_eq!(outcome.text, "");
    assert_eq!(outcome.finish_reason, pet_kernel::ports::FinishReason::Stop);
    assert!(outcome.tool_calls.is_empty());
}

#[tokio::test]
async fn a_done_without_a_finish_reason_on_a_text_stream_is_a_stop() {
    // Pinned protocol decision: the terminator is what ends a text message. A
    // stream that carried text and `[DONE]` but no `finish_reason` is a normal
    // answer, because there is nothing left to guess about.
    let body = format!("{}{}", text_delta("ok"), DONE);
    let fixture = Fixture::start(body).await;
    let (outcome, _sink) = stream(&fixture).await;

    let outcome = outcome.expect("a terminated text stream completes");
    assert_eq!(outcome.text, "ok");
    assert_eq!(
        outcome.finish_reason,
        pet_kernel::ports::FinishReason::Stop,
        "no tool call was asked for, so the answer simply ended"
    );
}

#[tokio::test]
async fn a_done_without_a_finish_reason_on_a_tool_stream_is_a_protocol_failure() {
    // Pinned protocol decision, the other half: tools are the one thing that must
    // not be inferred. Without `finish_reason` there is no statement that the call
    // set is complete, and a `tool_use` default would be the adapter inventing
    // permission to run side effects.
    let body = format!(
        "{}{}{}{}",
        tool_name(0, "fs_write"),
        tool_arguments(0, "{\"path\":\"C:/work/a.txt\"}"),
        text_delta("writing"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let error = outcome.expect_err("tool calls without a declared reason are not dispatched");
    assert_eq!(
        error.class,
        ProviderErrorClass::Protocol,
        "the endpoint answered in a protocol we cannot read: {error:?}"
    );
    assert!(
        sink.tool_calls.is_empty(),
        "and nothing is dispatched on a guess: {:?}",
        sink.tool_calls
    );
    assert_eq!(fixture.requests(), 1);
}

// -- 5. malformed completed arguments -------------------------------------

#[tokio::test]
async fn malformed_arguments_after_done_are_a_refused_call_with_no_callbacks() {
    // Everything else about this stream is well formed: the call is complete, the
    // reason is `tool_calls`, `[DONE]` arrived. Only the arguments do not parse.
    // Wrapping the fragment in a placeholder object would hand the loop a call
    // whose arguments are not what the model asked for.
    let body = format!(
        "{}{}{}{}{}",
        text_delta("before tool"),
        tool_name(0, "fs_write"),
        tool_arguments(0, "{\"path\":\"C:/work/a.txt\""),
        finish("tool_calls"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    // Its own class rather than `Protocol`: the request was fine and the model's own
    // output was not, so the loop — not the wire — decides whether one bounded retry
    // with a note is allowed (D4.5-PROTOCOL-RETRY).
    let error = outcome.expect_err("unparsable arguments are a refused call");
    assert_eq!(
        error.class,
        ProviderErrorClass::MalformedToolCall,
        "{error:?}"
    );
    assert!(
        error.message.contains("fs.write") || error.message.contains("fs_write"),
        "the failure names the call it refused: {error:?}"
    );
    assert!(
        sink.tool_calls.is_empty(),
        "no tool callback for a call whose arguments do not parse: {:?}",
        sink.tool_calls
    );
    assert_eq!(fixture.requests(), 1);
}

#[tokio::test]
async fn a_valid_call_beside_a_malformed_one_dispatches_neither() {
    // Parallel calls are one answer. If one of them cannot be honoured, the round
    // is not a partial success: dispatching the readable half would let the model
    // believe both ran.
    let body = format!(
        "{}{}{}{}{}{}",
        tool_name(0, "fs_write"),
        tool_arguments(0, "{\"path\":\"C:/work/a.txt\"}"),
        tool_name(1, "fs_write"),
        tool_arguments(1, "{\"path\":"),
        finish("tool_calls"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let error = outcome.expect_err("a half-readable call set is not an answer");
    assert_eq!(
        error.class,
        ProviderErrorClass::MalformedToolCall,
        "{error:?}"
    );
    assert!(
        sink.tool_calls.is_empty(),
        "the valid sibling is not dispatched either: {:?}",
        sink.tool_calls
    );
}

#[tokio::test]
async fn non_object_arguments_are_rejected() {
    // `[]`, `42`, `"text"` and `null` are all JSON; none of them is an argument
    // object, and passing one through would put a value where the tool's field
    // names are expected.
    for raw in ["[]", "42", "null", "\"text\"", "[1,2]"] {
        let body = format!(
            "{}{}{}{}",
            tool_name(0, "fs_write"),
            tool_arguments(0, raw),
            finish("tool_calls"),
            DONE
        );
        let fixture = Fixture::start(body).await;
        let (outcome, sink) = stream(&fixture).await;
        let error = outcome
            .err()
            .unwrap_or_else(|| panic!("arguments {raw} are not an object"));
        // Same class as a fragment that does not parse: the call is unusable and the
        // remedy is the model's own (re-issue it), not the request's.
        assert_eq!(
            error.class,
            ProviderErrorClass::MalformedToolCall,
            "arguments {raw}: {error:?}"
        );
        assert!(
            sink.tool_calls.is_empty(),
            "arguments {raw} must not reach the sink"
        );
    }
}

#[tokio::test]
async fn a_call_with_no_argument_payload_carries_an_empty_object() {
    // The one shape that is not a parse: no `arguments` field arrived at all (or an
    // empty one). An empty payload has exactly one reading — the call takes no
    // arguments — so it becomes `{}` rather than `{"unparsed": ""}`, and a tool that
    // declares required fields refuses it downstream on its own terms.
    let body = format!(
        "{}{}{}{}",
        text_delta("listing"),
        chunk(json!({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"name": "fs_write"}}
        ]}}]})),
        finish("tool_calls"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let outcome = outcome.expect("a zero-argument call is usable");
    assert_eq!(outcome.tool_calls.len(), 1);
    assert_eq!(
        outcome.tool_calls[0].arguments,
        json!({}),
        "an absent payload is an empty object, not a placeholder for raw text"
    );
    assert_eq!(sink.tool_calls.len(), 1);
}

// -- 6. a length stop keeps its reason and prunes the incomplete call ------

#[tokio::test]
async fn length_truncation_prunes_the_incomplete_call_and_keeps_the_reason() {
    // A `length` stop is the provider *saying* it was cut off. That is a declared
    // truncation, not a protocol violation, so the turn keeps its reason and the
    // loop's bounded continuation applies — but the half-written call is dropped,
    // never dispatched.
    let body = format!(
        "{}{}{}{}{}",
        text_delta("before tool"),
        tool_name(0, "fs_write"),
        tool_arguments(0, "{\"path\":\""),
        finish("length"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let outcome = outcome.expect("a declared length stop is a usable outcome");
    assert_eq!(
        outcome.finish_reason,
        pet_kernel::ports::FinishReason::Length
    );
    assert_eq!(outcome.text, "before tool");
    assert!(
        outcome.tool_calls.is_empty(),
        "the incomplete call is pruned: {:?}",
        outcome.tool_calls
    );
    assert!(
        sink.tool_calls.is_empty(),
        "and it never reaches the sink: {:?}",
        sink.tool_calls
    );
}
