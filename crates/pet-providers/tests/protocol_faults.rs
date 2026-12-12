//! What a stream has to do when the bytes themselves are wrong.
//!
//! Three shapes were silently absorbed before this file existed (H0-A08/A22):
//!
//! * a `data:` line whose payload is not JSON;
//! * an `{"error": …}` frame — the endpoint's own refusal, sent inside a `200`;
//! * more than one `choices` entry in one answer.
//!
//! Each of them used to disappear into "ignored" and the answer still completed,
//! so a `[DONE]` after the mistake turned the wreckage into a `Stop`: the user got
//! a truncated answer with no error on it, and a tool call that was already
//! streaming could still be dispatched. The rule these tests pin is the opposite
//! one — a protocol mistake is a **sticky failure**: nothing from that response is
//! dispatched, and the terminator does not launder it into a completion.
//!
//! The endpoint is a real `127.0.0.1` fixture, so the bytes are the wire's own.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

use pet_kernel::cancel::CancelToken;
use pet_kernel::ports::{
    ChatMessage, FinishReason, ModelLimits, Provider, ProviderError, ProviderErrorClass,
    ProviderOutcome, ProviderRequest, RecordingSink, Role, ToolDeclaration,
};
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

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

fn tool(name: &str) -> ToolDeclaration {
    ToolDeclaration {
        name: name.to_string(),
        description: format!("{name} tool"),
        parameters: json!({"type": "object"}),
    }
}

fn request() -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".to_string(),
        provider_id: "openai-compatible:test".to_string(),
        model_id: "test-model".to_string(),
        messages: vec![ChatMessage::new(Role::User, "go")],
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

fn assert_protocol_failure(error: &ProviderError, what: &str) {
    assert_eq!(
        error.class,
        ProviderErrorClass::Protocol,
        "{what} is a protocol failure, not an answer: {error:?}"
    );
    assert!(
        !error.message.contains("sk-test"),
        "the diagnosis carries no credential: {error:?}"
    );
    assert!(
        !error.message.trim().is_empty(),
        "the failure has to say something: {error:?}"
    );
}

// -- A08: a data line whose payload is not JSON ----------------------------

#[tokio::test]
async fn an_unparsable_data_line_is_a_protocol_failure_not_a_silent_ignore() {
    // The endpoint streamed real text, then sent a frame that is not JSON, then
    // declared the message finished. Before the fix the bad frame was filed as
    // "ignored" and the terminator turned the wreckage into a `Stop`, so the caller
    // was handed a "complete" answer with a hole in it.
    let body = format!(
        "{}data: not-json-at-all\n\n{}{}",
        text_delta("half an answer"),
        finish("stop"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let error = outcome.expect_err("a frame that is not JSON is not an answer");
    assert_protocol_failure(&error, "an unparsable data line");
    let message = error.message.to_lowercase();
    assert!(
        message.contains("json") || message.contains("parse"),
        "the diagnosis names what could not be read: {error:?}"
    );
    assert!(
        message.contains("not-json-at-all"),
        "and quotes the bytes that failed, so it is diagnosable: {error:?}"
    );
    assert!(
        sink.tool_calls.is_empty(),
        "nothing from a refused response is dispatched: {:?}",
        sink.tool_calls
    );
    assert_eq!(
        fixture.requests(),
        1,
        "a protocol verdict is not a reason to ask the same question again"
    );
}

#[tokio::test]
async fn a_malformed_frame_before_the_terminator_is_sticky() {
    // The mistake arrives, then more *valid* frames do. The state is sticky: a later
    // good frame does not clear the refusal, because the answer as a whole is not
    // reproducible from bytes that did not all parse.
    let body = format!(
        "{}data: not-json-at-all\n\n{}{}",
        text_delta("first"),
        text_delta("second"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, _sink) = stream(&fixture).await;

    assert_protocol_failure(
        &outcome.expect_err("a sticky refusal survives the frames after it"),
        "a malformed frame followed by valid ones",
    );
}

// -- A08: the endpoint's own error frame -----------------------------------

#[tokio::test]
async fn an_error_frame_inside_a_200_is_a_failure_the_caller_sees() {
    // `{"error": …}` is how an OpenAI-compatible endpoint reports a refusal that it
    // could not put in the status line (it already sent 200). It carries no
    // `choices`, which is exactly why it used to be dropped.
    let body = format!(
        "{}{}{}",
        text_delta("some text"),
        chunk(json!({"error": {"message": "overloaded", "type": "server_error"}})),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let error = outcome.expect_err("an error frame is not an empty answer");
    assert_protocol_failure(&error, "a stream error frame");
    assert!(
        error.message.contains("overloaded"),
        "the endpoint's own words reach the caller: {error:?}"
    );
    assert!(
        sink.tool_calls.is_empty(),
        "nothing from a refused response is dispatched: {:?}",
        sink.tool_calls
    );
}

#[tokio::test]
async fn an_error_frame_after_a_complete_tool_call_dispatches_no_call() {
    // The dangerous ordering: the call set is complete, the reason says `tool_calls`,
    // and *then* the endpoint says the request failed. The calls were serialised from
    // an answer the provider itself disowned, so none of them may run.
    let body = format!(
        "{}{}{}{}{}",
        tool_name(0, "fs_write"),
        tool_arguments(0, "{\"path\":\"C:/work/a.txt\"}"),
        finish("tool_calls"),
        chunk(json!({"error": {"message": "upstream failed mid-stream"}})),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let error = outcome.expect_err("a disowned answer is not dispatched");
    assert_protocol_failure(&error, "an error frame after a complete call set");
    assert!(
        sink.tool_calls.is_empty(),
        "the call is never handed to the sink: {:?}",
        sink.tool_calls
    );
}

#[tokio::test]
async fn an_empty_error_field_is_not_a_failure() {
    // `{"error": null}` is what several gateways emit on the happy path. Only a real
    // error object is a refusal; a null field changes nothing.
    let body = format!(
        "{}{}{}",
        text_delta("ok"),
        chunk(json!({"error": null, "choices": []})),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, _sink) = stream(&fixture).await;

    let outcome = outcome.expect("a null error field is not a refusal");
    assert_eq!(outcome.text, "ok");
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
}

#[tokio::test]
async fn comments_and_heartbeats_are_still_ignored() {
    // The positive control for the two tests above: the lines that carry no content
    // are still allowed to carry none. Refusing these would fail every gateway that
    // sends keep-alives between frames.
    let body = format!(
        ": keep-alive\n\nevent: message\nid: 7\nretry: 1000\n\n{}{}{}",
        text_delta("ok"),
        finish("stop"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, _sink) = stream(&fixture).await;

    let outcome = outcome.expect("comments and heartbeats are not content");
    assert_eq!(outcome.text, "ok");
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
}

// -- A22: more than one choice ---------------------------------------------

#[tokio::test]
async fn two_choices_are_never_concatenated_into_one_answer() {
    // `n` is not part of the request body this adapter sends, so an answer with two
    // candidates is not the answer that was asked for. Both deltas used to be appended
    // to the same buffer, which produced "AB" — text no candidate ever said.
    let body = format!(
        "{}{}",
        chunk(json!({"choices": [
            {"index": 0, "delta": {"content": "A"}},
            {"index": 1, "delta": {"content": "B"}}
        ]})),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, _sink) = stream(&fixture).await;

    let error = outcome.expect_err("two candidates are not one answer");
    assert_protocol_failure(&error, "an answer with two choices");
    let message = error.message.to_lowercase();
    assert!(
        message.contains("choice") || message.contains("candidate"),
        "the diagnosis names the multiplicity it refused: {error:?}"
    );
}

#[tokio::test]
async fn a_second_choice_is_refused_even_when_the_selected_one_is_complete() {
    // The selected candidate answered fully; the extra one still makes the response
    // ambiguous, because "which candidate is the answer" is not a question this layer
    // may answer by picking the first one it saw.
    let body = format!(
        "{}{}{}{}",
        text_delta("only answer"),
        chunk(json!({"choices": [{"index": 1, "delta": {"content": "extra"}}]})),
        finish("stop"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, _sink) = stream(&fixture).await;

    assert_protocol_failure(
        &outcome.expect_err("a stray second candidate refuses the response"),
        "a second candidate beside a complete one",
    );
}

// -- A22: tool-call identity ------------------------------------------------

#[tokio::test]
async fn an_empty_tool_name_does_not_erase_the_name_already_seen() {
    // Endpoints do repeat `function.name` in later fragments, and some emit it empty
    // once the name is known. Treating the empty repeat as a value renamed the call to
    // the empty string, so a real `fs.write` became an undeclared name.
    let body = format!(
        "{}{}{}{}{}",
        tool_name(0, "fs_write"),
        chunk(json!({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"name": "", "arguments": "{\"path\":"}}
        ]}}]})),
        chunk(json!({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"name": "", "arguments": "\"C:/work/a.txt\"}"}}
        ]}}]})),
        finish("tool_calls"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let outcome = outcome.expect("an empty repeat is not a rename");
    assert_eq!(
        outcome.tool_calls.len(),
        1,
        "one call, not a new one per fragment"
    );
    assert_eq!(
        outcome.tool_calls[0].tool_name, "fs.write",
        "the name seen first survives the empty repeats"
    );
    assert_eq!(outcome.tool_calls[0].arguments["path"], "C:/work/a.txt");
    assert_eq!(sink.tool_calls.len(), 1);
}

#[tokio::test]
async fn two_different_names_for_one_index_are_a_protocol_failure() {
    // The same call index cannot be two different tools. Silently letting the last
    // name win would run a tool the model asked for second while the arguments may belong
    // to the first.
    let body = format!(
        "{}{}{}{}{}",
        tool_name(0, "fs_write"),
        tool_name(0, "fs_read"),
        tool_arguments(0, "{\"path\":\"C:/work/a.txt\"}"),
        finish("tool_calls"),
        DONE
    );
    let fixture = Fixture::start(body).await;
    let (outcome, sink) = stream(&fixture).await;

    let error = outcome.expect_err("one index cannot be two tools");
    assert_protocol_failure(&error, "two names for one call index");
    let message = error.message.to_lowercase();
    assert!(
        message.contains("fs_write") || message.contains("fs.write"),
        "the diagnosis names the clashing call: {error:?}"
    );
    assert!(
        sink.tool_calls.is_empty(),
        "nothing is dispatched from a refused response: {:?}",
        sink.tool_calls
    );
}
