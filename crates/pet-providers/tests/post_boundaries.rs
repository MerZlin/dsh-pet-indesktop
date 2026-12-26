//! What may reach the wire, and how many times it may do so.
//!
//! Two facts about one POST are decided outside any single protocol, so they are tested
//! here instead of once per adapter:
//!
//! * **B2 — a redirect may not outrun the re-read.** A `307`/`308` answers a POST with
//!   "send these same bytes to another URL", and `reqwest`'s default policy does exactly
//!   that, underneath the caller's attempt ledger. When the body was re-read for this
//!   attempt, following the redirect sends material the re-read just authorised *again*,
//!   without asking again — so it is refused, and a request with nothing live keeps the
//!   behaviour it always had.
//! * **I2 — construction is not an attempt.** An adapter that cannot express the
//!   conversation locally has not been refused by any endpoint: nothing goes out, the
//!   failure keeps the construction stage (`None`), and the attempt count stays what really
//!   went on the wire.
//!
//! Everything here runs against a real `127.0.0.1` fixture: a real socket, a real HTTP
//! exchange, and a counter for **every** request that arrives — including the one a
//! followed redirect would have produced. Nothing leaves the loopback interface.

use std::sync::{Arc, Mutex};

use pet_kernel::ports::{
    AttemptLedger, ChatMessage, ModelLimits, Provider, ProviderError, ProviderErrorClass,
    ProviderErrorStage, ProviderRequest, RecordingSink, Role, WireToolCall, ATTEMPT_LEDGER,
};
use pet_kernel::CancelToken;
use pet_providers::anthropic::{AnthropicConfig, AnthropicProvider};
use pet_providers::openai::{sample_request, OpenAiCompatConfig, OpenAiCompatProvider};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

// ---------------------------------------------------------------------------
// A loopback endpoint that answers from a script and keeps what arrived
// ---------------------------------------------------------------------------

/// One request as it reached the socket: the target of the request line and its body.
#[derive(Clone, Debug)]
struct Captured {
    target: String,
    body: String,
    auth: [bool; 3],
}

impl Captured {
    fn json(&self) -> serde_json::Value {
        serde_json::from_str(&self.body).unwrap_or(serde_json::Value::Null)
    }
}

#[derive(Clone)]
enum Reply {
    /// A `200` SSE body, sent verbatim.
    Sse(&'static str),
    /// A redirect to `location` on this same loopback endpoint.
    Redirect(u16, &'static str),
    Location(String),
    /// A retryable failure that names its own wait: `retry-after: 0` makes the adapter's
    /// next attempt immediate, so a transition between two attempts needs no backoff sleep.
    ///
    /// Gated like the test that uses it: with `retry` compiled out there is no second
    /// attempt for any status to ask for, so the variant would be unreachable code.
    #[cfg(feature = "retry")]
    Retryable(u16),
    /// A retryable failure whose `retry-after` is stated in seconds, so a test can make the
    /// backoff longer than the caller's own deadline without sleeping through it.
    #[cfg(feature = "retry")]
    RetryableAfter(u16, &'static str),
}

struct Endpoint {
    base_url: String,
    captured: Arc<Mutex<Vec<Captured>>>,
}

impl Endpoint {
    /// One reply for every request: for the cases where the endpoint never relents.
    async fn start(reply: Reply) -> Endpoint {
        Endpoint::script(vec![reply]).await
    }

    /// One reply per request, in order; the last entry repeats once the script is spent.
    async fn script(script: Vec<Reply>) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let captured = Arc::new(Mutex::new(Vec::new()));
        let seen = Arc::clone(&captured);
        let script = Arc::new(Mutex::new(script));
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let reply = {
                    let mut script = script.lock().expect("script");
                    if script.len() > 1 {
                        script.remove(0)
                    } else {
                        script.first().cloned().expect("one reply in the script")
                    }
                };
                let captured = Arc::clone(&seen);
                tokio::spawn(async move {
                    let Some((stream, request)) = read_request(stream).await else {
                        return;
                    };
                    captured.lock().expect("captured").push(request);
                    match reply {
                        Reply::Sse(body) => {
                            respond(stream, "200 OK", "text/event-stream", &[], body).await
                        }
                        Reply::Redirect(status, location) => {
                            respond(
                                stream,
                                &format!("{status} Redirect"),
                                "text/plain",
                                &[("location", location)],
                                "",
                            )
                            .await
                        }
                        Reply::Location(location) => {
                            respond(
                                stream,
                                "307 Redirect",
                                "text/plain",
                                &[("location", &location)],
                                "",
                            )
                            .await
                        }
                        #[cfg(feature = "retry")]
                        Reply::Retryable(status) => {
                            respond(
                                stream,
                                &format!("{status} Try Again"),
                                "text/plain",
                                &[("retry-after", "0")],
                                "",
                            )
                            .await
                        }
                        #[cfg(feature = "retry")]
                        Reply::RetryableAfter(status, after) => {
                            respond(
                                stream,
                                &format!("{status} Try Again"),
                                "text/plain",
                                &[("retry-after", after)],
                                "",
                            )
                            .await
                        }
                    }
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            captured,
        }
    }

    fn captured(&self) -> Vec<Captured> {
        self.captured.lock().expect("captured").clone()
    }

    fn request_count(&self) -> usize {
        self.captured().len()
    }

    /// Every request line target that arrived, in order.
    fn targets(&self) -> Vec<String> {
        self.captured()
            .into_iter()
            .map(|request| request.target)
            .collect()
    }
}

async fn read_request(mut stream: TcpStream) -> Option<(TcpStream, Captured)> {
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
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_string();
    assert!(
        head.starts_with("POST "),
        "model endpoint must receive POST"
    );
    let mut auth = [false; 3];
    for line in head.lines().skip(1) {
        let Some((name, value)) = line.split_once(':') else {
            continue;
        };
        for (i, (header, sentinel)) in [
            ("authorization", "Bearer sk-test-not-a-real-key"),
            ("x-api-key", "sk-ant-test-not-a-real-key"),
            ("x-goog-api-key", "gem-test-key"),
        ]
        .into_iter()
        .enumerate()
        {
            if name.eq_ignore_ascii_case(header) {
                auth[i] = value.trim() == sentinel;
            }
        }
    }
    let target = head
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .unwrap_or_default()
        .to_string();
    let declared: usize = head
        .to_ascii_lowercase()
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
    let body = String::from_utf8_lossy(&buffer[head_end..]).to_string();
    Some((stream, Captured { target, body, auth }))
}

async fn respond(
    mut stream: TcpStream,
    status: &str,
    content_type: &str,
    headers: &[(&str, &str)],
    body: &str,
) {
    let mut head = format!(
        "HTTP/1.1 {status}\r\ncontent-type: {content_type}\r\ncontent-length: {}\r\n",
        body.len()
    );
    for (name, value) in headers {
        head.push_str(&format!("{name}: {value}\r\n"));
    }
    head.push_str("\r\n");
    let _ = stream.write_all(head.as_bytes()).await;
    let _ = stream.write_all(body.as_bytes()).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

// ---------------------------------------------------------------------------
// One usable answer per protocol, so a followed redirect really completes
// ---------------------------------------------------------------------------

const OPENAI_STREAM: &str = "data: {\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\n\
data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n\
data: [DONE]\n\n";

const ANTHROPIC_STREAM: &str = "\
event: message_start\n\
data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":25,\"output_tokens\":1}}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":2}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";

const LIMITS: ModelLimits = ModelLimits {
    context_window: 200_000,
    max_output_tokens: 8_192,
};

/// The redirect target both adapters are pointed at: a path this fixture also serves, so a
/// followed redirect is observable as a request line rather than as an error.
const ELSEWHERE: &str = "/v1/cwd/moved";

fn openai_provider(endpoint: &Endpoint) -> OpenAiCompatProvider {
    let config =
        OpenAiCompatConfig::new(&format!("{}/v1", endpoint.base_url), "test-model", LIMITS);
    OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider")
}

fn anthropic_provider(endpoint: &Endpoint) -> AnthropicProvider {
    AnthropicProvider::with_key(
        AnthropicConfig::new(&format!("{}/v1", endpoint.base_url), "test-model", LIMITS),
        "sk-ant-test-not-a-real-key",
    )
    .expect("provider")
}

/// A history the Messages protocol cannot express: a stored tool call whose arguments are
/// a JSON array, which `serde_json::from_str` reads happily and `!input.is_object()`
/// refuses. Nothing about it is a wire fact — the failure happens before any request.
fn unencodable_anthropic_request() -> ProviderRequest {
    let mut assistant = ChatMessage::new(Role::Assistant, "reading");
    assistant.tool_calls = vec![WireToolCall {
        id: "toolu_1".to_string(),
        name: "fs_read".to_string(),
        arguments: "[1,2]".to_string(),
    }];
    let mut request = sample_request();
    request.provider_id = "anthropic:test-model".to_string();
    request.messages = vec![ChatMessage::new(Role::User, "read the note"), assistant, {
        let mut result = ChatMessage::new(Role::Tool, "the note says one");
        result.tool_call_id = "toolu_1".to_string();
        result
    }];
    request
}

async fn openai_stream(
    provider: &OpenAiCompatProvider,
    request: ProviderRequest,
) -> (
    Result<pet_kernel::ports::ProviderOutcome, ProviderError>,
    RecordingSink,
) {
    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request, &mut sink, CancelToken::new())
        .await;
    (outcome, sink)
}

async fn anthropic_stream(
    provider: &AnthropicProvider,
    request: ProviderRequest,
) -> Result<pet_kernel::ports::ProviderOutcome, ProviderError> {
    let mut sink = RecordingSink::default();
    provider
        .stream(request, &mut sink, CancelToken::new())
        .await
}

// ---------------------------------------------------------------------------
// B2: a redirect may not re-send a body that was re-read for this attempt
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_body_that_was_re_read_is_never_sent_anywhere_else() {
    for status in [307u16, 308] {
        let endpoint = Endpoint::start(Reply::Redirect(status, ELSEWHERE)).await;
        let provider = openai_provider(&endpoint).with_request_refresh(|request| {
            // A live block: this attempt's body is the one the re-read produced.
            request.messages[0].text = "re-read for this attempt".to_string();
            true
        });
        let error = openai_stream(&provider, sample_request())
            .await
            .0
            .expect_err("a redirect on a re-read body is not followed");
        assert_eq!(error.class, ProviderErrorClass::RequestRejected, "{status}");
        // The status line arrived and was read as a redirect, not as a broken body.
        assert_eq!(error.stage, Some(ProviderErrorStage::Header), "{status}");
        assert!(error.message.contains("redirect"), "{}", error.message);
        // …and it names the status it read, so "redirect" is not the only fact asserted.
        assert!(
            error.message.contains(&status.to_string()),
            "{}",
            error.message
        );
        // The status line arrived, so the endpoint really saw this request — and it is the
        // only one it saw.
        assert_eq!(error.attempts, 1, "{status}");
        assert_eq!(endpoint.request_count(), 1, "{status}: exactly one POST");
        assert_eq!(
            endpoint.targets(),
            vec!["/v1/chat/completions".to_string()],
            "{status}: no second request underneath the ledger"
        );
        // What did arrive is the re-read body, not the assembled one.
        assert_eq!(
            endpoint.captured()[0].json()["messages"][0]["content"],
            "re-read for this attempt"
        );
    }
}

#[tokio::test]
async fn a_request_with_nothing_live_keeps_following_redirects() {
    // No hook at all: the policy this build always had, byte for byte. The second entry is
    // the reply the redirect target gets.
    let endpoint = Endpoint::script(vec![
        Reply::Redirect(307, ELSEWHERE),
        Reply::Sse(OPENAI_STREAM),
    ])
    .await;
    let provider = openai_provider(&endpoint);
    let ledger = AttemptLedger::new(73, 1000);
    let (outcome, _) = ATTEMPT_LEDGER
        .scope(ledger.clone(), openai_stream(&provider, sample_request()))
        .await;
    let outcome = outcome.expect("a plain request follows the redirect and completes");
    assert_eq!(endpoint.request_count(), 2, "the redirect was followed");
    assert_eq!(
        endpoint.targets(),
        vec!["/v1/chat/completions".to_string(), ELSEWHERE.to_string()]
    );
    // The same bytes, which is the point of the protection: a `307` re-sends the body, and
    // only a body nothing re-read may be re-sent this way.
    assert_eq!(endpoint.captured()[0].body, endpoint.captured()[1].body);
    assert_eq!(outcome.attempts, 2);
    let sent = ledger.sent();
    assert_eq!(sent.len(), 2);
    assert!(sent[..1].iter().all(|frame| frame.prompt_tokens == 73
        && frame.failure_stage == Some(ProviderErrorStage::Header)));
    assert_eq!(sent[1].failure_stage, None);
}

#[tokio::test]
async fn a_hook_that_reports_nothing_live_keeps_following_redirects() {
    // The factory installs a hook on every adapter, so "a hook exists" is not the same fact
    // as "this request carries something re-read": a request with no live block keeps the
    // existing policy instead of being refused a redirect nobody had a reason to block.
    let endpoint = Endpoint::script(vec![
        Reply::Redirect(307, ELSEWHERE),
        Reply::Sse(OPENAI_STREAM),
    ])
    .await;
    let provider = openai_provider(&endpoint).with_request_refresh(|_request| false);
    openai_stream(&provider, sample_request())
        .await
        .0
        .expect("nothing live: the redirect is followed");
    assert_eq!(endpoint.request_count(), 2);
    assert_eq!(
        endpoint.targets(),
        vec!["/v1/chat/completions".to_string(), ELSEWHERE.to_string()]
    );
}

#[tokio::test]
async fn the_same_refusal_holds_for_the_messages_protocol() {
    let endpoint = Endpoint::start(Reply::Redirect(307, ELSEWHERE)).await;
    let provider = anthropic_provider(&endpoint).with_request_refresh(|request| {
        request.messages[0].text = "re-read for this attempt".to_string();
        true
    });
    let error = anthropic_stream(&provider, sample_request())
        .await
        .expect_err("a redirect on a re-read body is not followed");
    assert_eq!(error.class, ProviderErrorClass::RequestRejected);
    assert_eq!(error.stage, Some(ProviderErrorStage::Header));
    assert_eq!(error.attempts, 1);
    assert_eq!(endpoint.request_count(), 1);
    assert_eq!(endpoint.targets(), vec!["/v1/messages".to_string()]);
}

// ---------------------------------------------------------------------------
// B2: the answer is about this attempt's bytes, so it may change between attempts
// ---------------------------------------------------------------------------

/// The shape of the production hook (`pet_loop::refresh_application_request`): it is run
/// before every POST of one call and answers about *that* attempt. Here the first attempt
/// carries a block and every attempt after it carries the body the withdrawal left behind.
///
/// Gated with the test below: the transition needs a second attempt to exist, and a build
/// without `retry` makes exactly one request per call (`transport.rs`). The gate is a
/// compile-time one, like the switch it mirrors — the default build runs this test, and a
/// no-`retry` build does not run a test that could only fail.
#[cfg(feature = "retry")]
static FIRST_ATTEMPT_IS_LIVE: std::sync::atomic::AtomicBool =
    std::sync::atomic::AtomicBool::new(false);

#[cfg(feature = "retry")]
fn re_read_until_withdrawn(request: &mut ProviderRequest) -> bool {
    if FIRST_ATTEMPT_IS_LIVE.swap(false, std::sync::atomic::Ordering::SeqCst) {
        request.messages[0].text = "re-read for this attempt".to_string();
        AttemptLedger::stage_delta(20);
        true
    } else {
        request.messages[0].text = "the block was withdrawn".to_string();
        AttemptLedger::stage_delta(-10);
        false
    }
}

#[cfg(feature = "retry")]
#[tokio::test]
async fn a_body_whose_block_was_withdrawn_between_attempts_keeps_the_redirect_policy() {
    // One exchange, three POSTs. The endpoint asks for the first attempt again; by the
    // second one the authority has withdrawn the block, so that attempt carries nothing live
    // and is the ordinary request a redirect was always allowed to follow. Reading only the
    // first answer would leave the second attempt refusing a redirect nobody re-read for.
    FIRST_ATTEMPT_IS_LIVE.store(true, std::sync::atomic::Ordering::SeqCst);
    let endpoint = Endpoint::script(vec![
        Reply::Retryable(503),
        Reply::Redirect(307, ELSEWHERE),
        Reply::Sse(OPENAI_STREAM),
    ])
    .await;
    let provider = openai_provider(&endpoint).with_request_refresh(re_read_until_withdrawn);
    let ledger = AttemptLedger::new(73, 1000);
    let (outcome, _) = ATTEMPT_LEDGER
        .scope(ledger.clone(), openai_stream(&provider, sample_request()))
        .await;
    let outcome =
        outcome.expect("the second attempt carries no block, so its redirect is followed");

    let captured = endpoint.captured();
    assert_eq!(
        captured
            .iter()
            .map(|request| request.target.as_str())
            .collect::<Vec<_>>(),
        vec!["/v1/chat/completions", "/v1/chat/completions", ELSEWHERE],
        "two original POSTs, then the redirect target"
    );
    assert_eq!(
        captured[0].json()["messages"][0]["content"],
        "re-read for this attempt"
    );
    // The attempt that stopped being live is encoded again, without the block…
    assert_eq!(
        captured[1].json()["messages"][0]["content"],
        "the block was withdrawn"
    );
    // The explicit redirect uses the withdrawal frame and the exact same bytes.
    assert_eq!(captured[2].body, captured[1].body);
    assert_eq!(outcome.attempts, 3);
    let sent = ledger.sent();
    assert_eq!(sent.len(), 3);
    assert_eq!(
        sent.iter().map(|frame| frame.delta).collect::<Vec<_>>(),
        [20, -10, -10]
    );
    assert_eq!(
        sent.iter()
            .map(|frame| frame.prompt_tokens)
            .collect::<Vec<_>>(),
        [93, 63, 63]
    );
    assert!(sent[..2]
        .iter()
        .all(|frame| frame.failure_stage == Some(ProviderErrorStage::Header)));
    assert_eq!(sent[2].failure_stage, None);
}

// ---------------------------------------------------------------------------
// I2: construction is not an attempt
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_history_that_cannot_be_encoded_sends_nothing_and_spends_no_attempt() {
    let endpoint = Endpoint::start(Reply::Sse(ANTHROPIC_STREAM)).await;
    let provider = anthropic_provider(&endpoint).with_request_refresh(|request| {
        request.messages[0].text = "re-read for this attempt".to_string();
        true
    });
    let error = anthropic_stream(&provider, unencodable_anthropic_request())
        .await
        .expect_err("this conversation has no Messages spelling");
    assert_eq!(error.class, ProviderErrorClass::Internal);
    // The construction stage, not one an attempt produced: the old report claimed the
    // protocol stage of a request that was never sent.
    assert!(error.stage.is_none(), "{:?}", error.stage);
    assert_eq!(error.attempts, 0, "no attempt went on the wire");
    assert_eq!(endpoint.request_count(), 0, "zero POSTs");
}

#[tokio::test]
async fn the_caller_s_budget_is_checked_before_anything_is_re_read() {
    // Priority that must not move: with no hook the body is encoded at construction and its
    // refusal wins over the empty budget; with a hook the plan comes first and an empty
    // budget is the answer without a re-read or an encode.
    let endpoint = Endpoint::start(Reply::Sse(ANTHROPIC_STREAM)).await;
    let mut request = unencodable_anthropic_request();
    request.attempts_remaining = 0;

    let unhooked = anthropic_provider(&endpoint);
    let error = anthropic_stream(&unhooked, request.clone())
        .await
        .expect_err("the conversation cannot be encoded");
    assert!(
        error.message.contains("cannot be encoded"),
        "{}",
        error.message
    );

    let hooked = anthropic_provider(&endpoint).with_request_refresh(|_request| true);
    let error = anthropic_stream(&hooked, request)
        .await
        .expect_err("no attempt was allowed");
    assert!(
        error.message.contains("allowed no HTTP attempt"),
        "{}",
        error.message
    );
    assert_eq!(endpoint.request_count(), 0);
}

// ---------------------------------------------------------------------------
// The counter itself: every POST this file asserts is one the fixture saw
// ---------------------------------------------------------------------------

#[tokio::test]
async fn the_fixture_counts_one_post_per_completion() {
    let endpoint = Endpoint::start(Reply::Sse(OPENAI_STREAM)).await;
    let provider = openai_provider(&endpoint);
    openai_stream(&provider, sample_request())
        .await
        .0
        .expect("a plain answer completes");
    assert_eq!(endpoint.request_count(), 1);
    assert_eq!(endpoint.targets(), vec!["/v1/chat/completions".to_string()]);
}

#[tokio::test]
async fn relative_locations_are_joined_at_each_hop_and_preserve_bearer() {
    let endpoint = Endpoint::script(vec![
        Reply::Redirect(308, "../other/first"),
        Reply::Redirect(307, "second"),
        Reply::Sse(OPENAI_STREAM),
    ])
    .await;
    let outcome = openai_stream(&openai_provider(&endpoint), sample_request())
        .await
        .0
        .unwrap();
    assert_eq!(outcome.attempts, 3);
    assert_eq!(
        endpoint.targets(),
        [
            "/v1/chat/completions",
            "/v1/other/first",
            "/v1/other/second"
        ]
    );
    let captured = endpoint.captured();
    assert!(captured
        .iter()
        .all(|post| post.auth == [true, false, false] && post.body == captured[0].body));
}

#[tokio::test]
async fn cross_origin_redirects_send_no_request_even_without_bearer() {
    use pet_providers::gemini::{GeminiConfig, GeminiProvider};
    use pet_providers::responses::{ResponsesConfig, ResponsesProvider};
    let target = Endpoint::start(Reply::Sse(OPENAI_STREAM)).await;
    for dialect in 0..5 {
        let source = Endpoint::start(Reply::Location(format!(
            "{}/moved?test-secret",
            target.base_url
        )))
        .await;
        let endpoint = format!("{}/v1", source.base_url);
        let provider: Box<dyn Provider> = match dialect {
            0 => Box::new(openai_provider(&source)),
            1 => Box::new(
                OpenAiCompatProvider::without_key(
                    OpenAiCompatConfig::new(&endpoint, "test-model", LIMITS)
                        .with_auth_mode(pet_providers::auth::AuthMode::None),
                )
                .unwrap(),
            ),
            2 => Box::new(anthropic_provider(&source)),
            3 => Box::new(
                GeminiProvider::with_key(
                    GeminiConfig::new(&endpoint, "test-model", LIMITS),
                    "gem-test-key",
                )
                .unwrap(),
            ),
            _ => Box::new(
                ResponsesProvider::with_key(
                    ResponsesConfig::new(&endpoint, "test-model", LIMITS),
                    "sk-test-not-a-real-key",
                )
                .unwrap(),
            ),
        };
        let mut sink = RecordingSink::default();
        let error = provider
            .stream(sample_request(), &mut sink, CancelToken::new())
            .await
            .unwrap_err();
        assert_eq!(error.attempts, 1);
        assert_eq!(error.stage, Some(ProviderErrorStage::Header));
        assert!(!error.message.contains("test-secret"));
        assert_eq!(source.request_count(), 1);
        assert_eq!(
            source.captured()[0].auth,
            match dialect {
                0 | 4 => [true, false, false],
                1 => [false, false, false],
                2 => [false, true, false],
                _ => [false, false, true],
            }
        );
        assert_eq!(target.request_count(), 0);
    }
}

#[tokio::test]
async fn method_changing_and_invalid_redirects_are_not_dispatched() {
    for reply in [
        Reply::Redirect(301, ELSEWHERE),
        Reply::Redirect(302, ELSEWHERE),
        Reply::Redirect(303, ELSEWHERE),
        Reply::Redirect(307, "/bad%xx"),
        Reply::Redirect(307, ""),
        Reply::Redirect(307, "#loop"),
    ] {
        let endpoint = Endpoint::start(reply).await;
        let error = openai_stream(&openai_provider(&endpoint), sample_request())
            .await
            .0
            .unwrap_err();
        assert_eq!(error.class, ProviderErrorClass::RequestRejected);
        assert_eq!(error.attempts, 1);
        assert_eq!(endpoint.request_count(), 1);
    }
}

#[cfg(feature = "retry")]
#[tokio::test]
async fn non_live_retry_freezes_updated_bytes_and_cost_for_redirect() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    static PREPARES: AtomicUsize = AtomicUsize::new(0);
    let endpoint = Endpoint::script(vec![
        Reply::Redirect(307, ELSEWHERE),
        Reply::Retryable(503),
        Reply::Redirect(307, ELSEWHERE),
        Reply::Sse(OPENAI_STREAM),
    ])
    .await;
    let provider = openai_provider(&endpoint).with_request_refresh(|request| {
        let updated = PREPARES.fetch_add(1, Ordering::SeqCst) >= 2;
        request.messages[0].text = if updated { "updated" } else { "original" }.into();
        AttemptLedger::stage_delta(if updated { 8 } else { 4 });
        false
    });
    let mut request = sample_request();
    request.attempts_remaining = 8;
    let ledger = AttemptLedger::new(73, 1000);
    let (result, _) = ATTEMPT_LEDGER
        .scope(ledger.clone(), openai_stream(&provider, request))
        .await;
    assert_eq!(result.unwrap().attempts, 4);
    let captured = endpoint.captured();
    assert_eq!(
        endpoint.targets(),
        [
            "/v1/chat/completions",
            ELSEWHERE,
            "/v1/chat/completions",
            ELSEWHERE
        ]
    );
    assert_eq!(captured[0].body, captured[1].body);
    assert_eq!(captured[2].body, captured[3].body);
    assert_eq!(captured[2].json()["messages"][0]["content"], "updated");
    assert_eq!(
        ledger
            .sent()
            .iter()
            .map(|frame| frame.delta)
            .collect::<Vec<_>>(),
        [4, 4, 8, 8]
    );
}

#[tokio::test]
async fn redirect_cap_never_submits_a_seventh_post() {
    let endpoint = Endpoint::script(vec![
        Reply::Redirect(307, "/hop-2"),
        Reply::Redirect(307, "/hop-3"),
        Reply::Redirect(307, "/hop-4"),
        Reply::Redirect(307, "/hop-5"),
        Reply::Redirect(307, "/hop-6"),
        Reply::Redirect(307, "/hop-7"),
        Reply::Sse(OPENAI_STREAM),
    ])
    .await;
    let mut request = sample_request();
    request.attempts_remaining = 99;
    let error = openai_stream(&openai_provider(&endpoint), request)
        .await
        .0
        .unwrap_err();
    assert_eq!(error.attempts, 6);
    assert_eq!(
        endpoint.targets(),
        [
            "/v1/chat/completions",
            "/hop-2",
            "/hop-3",
            "/hop-4",
            "/hop-5",
            "/hop-6"
        ]
    );
}

#[tokio::test]
async fn redirect_cannot_replay_after_review_changes_body_delta_or_liveness() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    static PREPARES: AtomicUsize = AtomicUsize::new(0);
    for variant in 0..3 {
        PREPARES.store(variant * 2, Ordering::SeqCst);
        let endpoint = Endpoint::script(vec![
            Reply::Redirect(307, ELSEWHERE),
            Reply::Sse(OPENAI_STREAM),
        ])
        .await;
        let provider = openai_provider(&endpoint).with_request_refresh(|request| {
            match PREPARES.fetch_add(1, Ordering::SeqCst) {
                1 => request.messages[0].text = "modified after redirect".into(),
                3 => AttemptLedger::stage_delta(1),
                5 => return true,
                _ => {}
            }
            false
        });
        let ledger = AttemptLedger::new(73, 1000);
        let (result, _) = ATTEMPT_LEDGER
            .scope(ledger.clone(), openai_stream(&provider, sample_request()))
            .await;
        assert_eq!(result.unwrap_err().attempts, 1, "variant {variant}");
        assert_eq!(ledger.sent().len(), 1);
        assert_eq!(endpoint.targets(), ["/v1/chat/completions"]);
    }
}

// ---------------------------------------------------------------------------
// The deadline owns the backoff, and a Stop owns the deadline
// ---------------------------------------------------------------------------

/// A `503` header really landed and its frame is reserved; the caller's deadline cannot pay
/// for the backoff the endpoint asked for, so the next POST does not happen. The decision is
/// taken from the two numbers, so this test never sleeps through the wait.
#[cfg(feature = "retry")]
#[tokio::test]
async fn a_deadline_during_backoff_keeps_the_first_post_reserved_and_sends_no_second() {
    let endpoint = Endpoint::start(Reply::RetryableAfter(503, "2")).await;
    let mut request = sample_request();
    request.attempts_remaining = 8;
    request.deadline_ms = Some(250);
    let ledger = AttemptLedger::new(73, 1000);
    let (result, _) = ATTEMPT_LEDGER
        .scope(
            ledger.clone(),
            openai_stream(&openai_provider(&endpoint), request),
        )
        .await;
    let error = result.expect_err("the retry backoff does not fit the deadline");
    assert!(error.deadline_exceeded, "{error:?}");
    assert_eq!(error.attempts, 1, "one POST was made");
    assert!(
        error.stage.is_none(),
        "the call never left the backoff: {:?}",
        error.stage
    );
    assert!(
        error.message.contains("does not permit the retry backoff"),
        "{}",
        error.message
    );
    assert_eq!(endpoint.request_count(), 1, "the next POST was not sent");
    let sent = ledger.sent();
    assert_eq!(
        sent.len(),
        1,
        "the first attempt is still the one the ledger knows"
    );
    assert_eq!(
        sent[0].prompt_tokens, 73,
        "its prompt charge is kept, not lost"
    );
    assert_eq!(
        sent[0].failure_stage,
        Some(ProviderErrorStage::Header),
        "the 503 was framed"
    );
}

/// Stop has priority over a deadline that is due at the same moment: a token cancelled before
/// the call sends nothing and spends nothing, even with an endpoint that would answer 503.
#[cfg(feature = "retry")]
#[tokio::test]
async fn a_cancelled_token_beats_a_due_deadline_and_sends_nothing() {
    let endpoint = Endpoint::start(Reply::RetryableAfter(503, "2")).await;
    let cancel = CancelToken::new();
    assert!(cancel.cancel("user_stop", "2026-01-01T00:00:00Z"));
    let mut request = sample_request();
    request.attempts_remaining = 8;
    request.deadline_ms = Some(250);
    let mut sink = RecordingSink::default();
    let error = openai_provider(&endpoint)
        .stream(request, &mut sink, cancel)
        .await
        .expect_err("a stopped call is not sent");
    assert_eq!(error.class, ProviderErrorClass::Cancelled);
    assert!(!error.deadline_exceeded);
    assert_eq!(error.attempts, 0);
    assert_eq!(endpoint.request_count(), 0);
}

/// The clock can cross the deadline while the body is being built. The adapter re-reads it
/// after construction and before the claim, so the first POST is not sent; nothing needs to
/// sleep because the crossing is caused by the construction itself.
#[tokio::test]
async fn a_deadline_crossed_while_the_body_is_built_sends_no_post() {
    let endpoint = Endpoint::start(Reply::Sse(OPENAI_STREAM)).await;
    let provider = openai_provider(&endpoint).with_request_refresh(|_request| {
        std::thread::sleep(std::time::Duration::from_millis(25));
        false
    });
    let mut request = sample_request();
    request.attempts_remaining = 4;
    request.deadline_ms = Some(1);
    let ledger = AttemptLedger::new(73, 1000);
    let (result, _) = ATTEMPT_LEDGER
        .scope(ledger.clone(), openai_stream(&provider, request))
        .await;
    let error = result.expect_err("the deadline was already past when the body was ready");
    assert!(error.deadline_exceeded, "{error:?}");
    assert!(error.stage.is_none(), "{:?}", error.stage);
    assert_eq!(error.attempts, 0, "no attempt was claimed");
    assert!(
        error.message.contains("still being built"),
        "{}",
        error.message
    );
    assert_eq!(endpoint.request_count(), 0);
    assert!(ledger.sent().is_empty());
}

/// The decision itself, with no socket and no sleep: a wait longer than what the deadline
/// has left is refused by comparing the two numbers. This is what keeps the retry from being
/// attempted rather than attempted-and-interrupted.
#[cfg(feature = "retry")]
#[test]
fn a_backoff_that_does_not_fit_the_deadline_is_refused_from_the_numbers() {
    use pet_providers::retry::AttemptFailure;
    use pet_providers::transport::{AfterFailure, AttemptBudget};
    let mut budget = AttemptBudget::plan(8, Some(250)).expect("a budget with a deadline");
    let failure = AttemptFailure {
        class: ProviderErrorClass::ServerError,
        retry_after: Some(std::time::Duration::from_secs(2)),
        message: "503".to_string(),
        stage: ProviderErrorStage::Header,
    };
    assert!(
        matches!(budget.after_failure(&failure), AfterFailure::Deadline),
        "2 s of backoff do not fit in 250 ms"
    );
    assert_eq!(budget.made(), 0, "the decision itself sends nothing");
}
