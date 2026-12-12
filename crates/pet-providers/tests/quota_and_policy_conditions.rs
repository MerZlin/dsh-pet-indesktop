//! Two failures the status line cannot express, and what they cost.
//!
//! Both used to be classified by status alone, and both were classified wrong:
//!
//! * an **exhausted quota** arrives as a 429 — the endpoint's own spelling of "come
//!   back later" — so it was retried like congestion. The retries spend the turn's
//!   budget re-sending a request the account cannot pay for, and the turn finally
//!   reports a bill as if it were traffic;
//! * a **content-policy refusal** arrives as the same 400 a malformed parameter does,
//!   so it was reported as "your request was wrong" — which points the user at
//!   parameters and prompt size when the content is what the endpoint refused.
//!
//! The conditions live inside the body (`error.code` / `error.type` / `error.status`),
//! so the fix is a structured read of the body that wins over the status, plus two
//! classes that are not retryable. What these tests hold down:
//!
//! * the two conditions are recognised, and `is_retryable` is false for both — the
//!   policy's give-up follows from that, not from a special case;
//! * every other error body keeps the verdict it had: `invalid_request_error`,
//!   `rate_limit_error`, prose, empty and truncated bodies are all `classify_status`;
//! * nothing is matched as a substring, so a body that merely *mentions* a quota is
//!   not a quota verdict;
//! * end to end on `127.0.0.1`: an exhausted quota costs exactly one request, while a
//!   plain 429 on the same path still costs two. The second half is the control that
//!   makes the first half a decision rather than a counter that cannot move.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pet_kernel::ports::{
    ModelLimits, Provider, ProviderError, ProviderErrorClass, ProviderOutcome, RecordingSink,
};
use pet_kernel::CancelToken;
use pet_providers::openai::{sample_request, OpenAiCompatConfig, OpenAiCompatProvider};
use pet_providers::{
    class_from_error_body, classify_failure, classify_status, RetryDecision, RetryPolicy,
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

const OK_STREAM: &str = "data: {\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\n\
data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n\
data: [DONE]\n\n";

/// What an endpoint says when the account has no credit left. OpenAI's own shape, and
/// the one that made this bug live: `insufficient_quota` on a 429.
const QUOTA_BODY: &str =
    "{\"error\":{\"message\":\"You exceeded your current quota, please check your plan and \
billing details.\",\"type\":\"insufficient_quota\",\"param\":null,\"code\":\"insufficient_quota\"}}";

/// A 429 that really is congestion: no condition code anywhere in it.
const PLAIN_RATE_LIMIT_BODY: &str = "{\"error\":{\"message\":\"Rate limit reached for requests\"}}";

/// What an endpoint says when it will not run the content.
const POLICY_BODY: &str =
    "{\"error\":{\"message\":\"Your request was rejected by the safety system.\",\
\"type\":\"invalid_request_error\",\"code\":\"content_policy_violation\"}}";

/// A 400 that is a parameter complaint: the shape `RequestRejected` is for.
const BAD_PARAM_BODY: &str = "{\"error\":{\"message\":\"bad param: temperature must be <= 2\"}}";

// -- A. the two conditions, and the retry decision that follows -------------

#[test]
fn an_exhausted_quota_behind_a_429_is_not_a_rate_limit() {
    // The core of the fix: the status says "less traffic", the body says "no money".
    let class = class_from_error_body(QUOTA_BODY).expect("the code is in the body");
    assert_eq!(class, ProviderErrorClass::QuotaExhausted);
    assert!(!class.is_retryable(), "waiting does not refill an account");

    let verdict = classify_failure(429, None, QUOTA_BODY);
    assert_eq!(verdict.class, ProviderErrorClass::QuotaExhausted);
    // The policy's give-up is a consequence of the class, not a second special case.
    assert_eq!(
        RetryPolicy::default().decide(verdict.class, 0, None, 0.5),
        RetryDecision::GiveUp,
        "no retries are spent on a request the account cannot pay for"
    );

    // Control, same status and same path: a 429 with no condition code is still the
    // rate limit it says it is, and it is still asked again.
    let control = classify_failure(429, None, PLAIN_RATE_LIMIT_BODY);
    assert_eq!(control.class, ProviderErrorClass::RateLimited);
    assert!(control.class.is_retryable());
    assert!(
        matches!(
            RetryPolicy::default().decide(control.class, 0, None, 0.5),
            RetryDecision::RetryAfter(_)
        ),
        "a plain 429 keeps its retry"
    );
}

#[test]
fn a_content_refusal_behind_a_400_is_not_a_bad_parameter() {
    let class = class_from_error_body(POLICY_BODY).expect("the code is in the body");
    assert_eq!(class, ProviderErrorClass::ContentFiltered);
    assert!(!class.is_retryable(), "the endpoint pronounced on this one");
    assert_eq!(
        RetryPolicy::default().decide(class, 0, None, 0.5),
        RetryDecision::GiveUp
    );

    // Control: a 400 about a parameter is the class it always was.
    let control = classify_failure(400, None, BAD_PARAM_BODY);
    assert_eq!(control.class, ProviderErrorClass::RequestRejected);
    // And the two are not told apart only by their class names: the sentence a turn
    // shows has to differ too, or the user reads "your request was wrong" twice.
    assert_ne!(
        ProviderErrorClass::ContentFiltered.remedy(),
        ProviderErrorClass::RequestRejected.remedy(),
        "a content refusal is not reported as a malformed request"
    );
}

#[test]
fn every_marker_of_both_families_is_recognised_wherever_it_is_spelled() {
    // All four quota spellings, and all three content spellings, in each of the three
    // paths the adapters' endpoints use for them.
    for (markers, expected) in [
        (
            &[
                "insufficient_quota",
                "quota_exceeded",
                "billing_hard_limit_reached",
                "billing_not_active",
            ][..],
            ProviderErrorClass::QuotaExhausted,
        ),
        (
            &[
                "content_policy_violation",
                "content_filter",
                "content_policy_error",
            ][..],
            ProviderErrorClass::ContentFiltered,
        ),
    ] {
        for marker in markers {
            for field in ["code", "type", "status"] {
                let body = format!("{{\"error\":{{\"{field}\":\"{marker}\"}}}}");
                assert_eq!(class_from_error_body(&body), Some(expected), "{body}");
            }
            // Case is the endpoint's business, not a reason to miss the condition.
            let body = format!("{{\"error\":{{\"code\":\"{}\"}}}}", marker.to_uppercase());
            assert_eq!(class_from_error_body(&body), Some(expected), "{body}");
        }
    }
}

#[test]
fn anthropic_and_unrelated_error_types_keep_their_status_verdict() {
    // Anthropic repeats the condition in `error.type` under its top-level
    // `{"type":"error"}`. Neither of these two is a quota or a policy refusal, so the
    // status decides exactly as it did before this classification existed.
    for (body, status) in [
        (
            "{\"type\":\"error\",\"error\":{\"type\":\"invalid_request_error\",\"message\":\"x\"}}",
            400u16,
        ),
        (
            "{\"type\":\"error\",\"error\":{\"type\":\"rate_limit_error\",\"message\":\"x\"}}",
            429u16,
        ),
    ] {
        assert_eq!(class_from_error_body(body), None, "{body}");
        assert_eq!(
            classify_failure(status, Some("1"), body),
            classify_status(status, Some("1")),
            "the old verdict is the verdict: {body}"
        );
    }
}

#[test]
fn a_body_that_is_not_json_fails_open_to_the_status() {
    // Prose, empty, truncated, and a JSON array: none of them can name a condition,
    // and none of them may be guessed at. A truncated body is the realistic one — the
    // read is bounded, so a long error page arrives cut in half.
    for body in [
        "the account has insufficient_quota, sorry",
        "",
        "   ",
        "{\"error\":{\"code\":\"insufficient_qu",
        "[]",
        "{\"error\":\"insufficient_quota\"}",
        "{\"error\":{\"code\":42}}",
    ] {
        // One read for every status: the body either names a condition or it does not,
        // and the status is not an input to this half of the question.
        assert_eq!(class_from_error_body(body), None, "{body:?}");
    }
    for status in [400u16, 429, 500, 503] {
        for body in ["not json at all", "", "{\"error\":{"] {
            assert_eq!(
                classify_failure(status, Some("2"), body),
                classify_status(status, Some("2")),
                "{status} {body:?}"
            );
        }
    }
}

#[test]
fn a_body_that_only_mentions_a_quota_is_not_a_quota_verdict() {
    // The one thing a substring match would have got wrong: prose about quota, and a
    // code that merely contains the marker, both stay what the status says.
    for body in [
        "{\"error\":{\"message\":\"your insufficient_quota is fine, no action needed\"}}",
        "{\"error\":{\"code\":\"insufficient_quota_but_not_really\"}}",
        "{\"error\":{\"code\":\"no_quota_exceeded_yet\"}}",
        "{\"error\":{\"message\":\"content_filter\"}}",
    ] {
        assert_eq!(class_from_error_body(body), None, "{body}");
    }
}

#[test]
fn a_condition_code_wins_over_a_status_that_says_something_else() {
    // The condition is the specific fact and the status is the generic one, so the
    // condition wins. This is also why a quota cannot hide behind whichever status a
    // gateway chooses: 503 here is the same spent account as the 429 above, and
    // retrying it as a server error is the defect with a different number.
    let verdict = classify_failure(503, None, QUOTA_BODY);
    assert_eq!(verdict.class, ProviderErrorClass::QuotaExhausted);
    assert!(!verdict.class.is_retryable());
    assert_eq!(
        RetryPolicy::default().decide(verdict.class, 0, None, 0.5),
        RetryDecision::GiveUp,
        "a 503 that names a spent quota is not the transient 503 it looks like"
    );
    // The same for a content refusal dressed as an internal error.
    let verdict = classify_failure(500, None, POLICY_BODY);
    assert_eq!(verdict.class, ProviderErrorClass::ContentFiltered);
    assert!(!verdict.class.is_retryable());
    // A status that is not a verdict at all cannot downgrade the body either: the read
    // of the condition is the body's alone, which is why the two halves of the question
    // are two functions.
    let verdict = classify_failure(302, None, QUOTA_BODY);
    assert_eq!(verdict.class, ProviderErrorClass::QuotaExhausted);
    assert_eq!(
        classify_status(302, None).class,
        ProviderErrorClass::Protocol
    );
}

#[test]
fn a_retry_after_beside_a_spent_quota_is_parsed_and_never_waited_on() {
    // Parsing and acting are two different questions: the header is still read out of
    // the response (so nothing about it changed), and the policy still refuses to
    // spend a retry on it.
    let verdict = classify_failure(429, Some("30"), QUOTA_BODY);
    assert_eq!(verdict.class, ProviderErrorClass::QuotaExhausted);
    assert_eq!(verdict.retry_after, Some(Duration::from_secs(30)));
    assert_eq!(
        RetryPolicy::default().decide(verdict.class, 0, verdict.retry_after, 0.5),
        RetryDecision::GiveUp,
        "a header cannot make a non-retryable class retryable"
    );
    // And an unreadable header is still only the loss of the hint, not the class.
    let verdict = classify_failure(429, Some("soon"), QUOTA_BODY);
    assert_eq!(verdict.class, ProviderErrorClass::QuotaExhausted);
    assert_eq!(verdict.retry_after, None);
}

// -- B. the same two conditions, end to end on a loopback endpoint ---------

/// One scripted answer.
#[derive(Clone, Copy)]
enum Answer {
    /// A complete, usable SSE stream.
    Stream,
    /// An error status with a body and an optional `Retry-After`.
    Status {
        code: u16,
        body: &'static str,
        retry_after: Option<&'static str>,
    },
}

struct Fixture {
    base_url: String,
    requests: Arc<AtomicUsize>,
}

impl Fixture {
    async fn start(answers: Vec<Answer>) -> Fixture {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let requests = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&requests);
        let answers = Arc::new(Mutex::new(answers));
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                counter.fetch_add(1, Ordering::SeqCst);
                let answer = {
                    let mut queue = answers.lock().expect("answer queue");
                    if queue.len() > 1 {
                        queue.remove(0)
                    } else {
                        queue.first().copied().unwrap_or(Answer::Stream)
                    }
                };
                tokio::spawn(serve(stream, answer));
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

fn response_bytes(answer: Answer) -> Vec<u8> {
    match answer {
        Answer::Stream => format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
Content-Length: {}\r\nConnection: close\r\n\r\n{OK_STREAM}",
            OK_STREAM.len()
        )
        .into_bytes(),
        Answer::Status {
            code,
            body,
            retry_after,
        } => {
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

/// Answers one connection, after the whole request has been read: closing the socket
/// before the request is in would reset the response the client is still reading.
async fn serve(mut stream: TcpStream, answer: Answer) {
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
    let _ = stream.write_all(&response_bytes(answer)).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

async fn run(fixture: &Fixture) -> Result<ProviderOutcome, ProviderError> {
    let provider = fixture.provider();
    let mut sink = RecordingSink::default();
    provider
        .stream(sample_request(), &mut sink, CancelToken::new())
        .await
}

#[tokio::test]
async fn an_exhausted_quota_costs_exactly_one_request() {
    // The defect this file exists for: this used to be two or four requests against an
    // account that cannot pay for any of them. The queue's second entry is a real
    // answer, so a retry would not merely be counted — it would succeed, and the
    // `expect_err` below would be the failure.
    let fixture = Fixture::start(vec![
        Answer::Status {
            code: 429,
            body: QUOTA_BODY,
            retry_after: Some("0"),
        },
        Answer::Stream,
    ])
    .await;
    let error = run(&fixture)
        .await
        .expect_err("a spent quota is not an answer");
    assert_eq!(error.class, ProviderErrorClass::QuotaExhausted);
    assert_eq!(
        fixture.requests(),
        1,
        "an exhausted quota is not asked again"
    );
    // The endpoint's own words still reach the user, and so does the fact that this is
    // not congestion.
    assert!(
        error.message.contains("quota"),
        "the endpoint's diagnosis survives: {}",
        error.message
    );
    let remedy = error.class.remedy().expect("this class names its remedy");
    assert!(
        remedy.contains("not a rate limit"),
        "the sentence has to say what this is not: {remedy}"
    );
}

#[cfg(feature = "retry")]
#[tokio::test]
async fn a_plain_rate_limit_on_the_same_path_is_still_asked_again() {
    // The control for the test above: same status, same adapters, same policy — only
    // the body differs, and the retry it earns still happens.
    let fixture = Fixture::start(vec![
        Answer::Status {
            code: 429,
            body: PLAIN_RATE_LIMIT_BODY,
            retry_after: Some("0"),
        },
        Answer::Stream,
    ])
    .await;
    let outcome = run(&fixture).await.expect("the retry succeeds");
    assert_eq!(outcome.text, "ok");
    assert_eq!(fixture.requests(), 2, "a rate limit is still retried");
}

#[tokio::test]
async fn a_content_refusal_costs_exactly_one_request() {
    let fixture = Fixture::start(vec![
        Answer::Status {
            code: 400,
            body: POLICY_BODY,
            retry_after: None,
        },
        Answer::Stream,
    ])
    .await;
    let error = run(&fixture).await.expect_err("a refusal is not an answer");
    assert_eq!(error.class, ProviderErrorClass::ContentFiltered);
    assert_eq!(fixture.requests(), 1);
    // The 400 with no condition code beside it still reports as a rejected request, on
    // the same path, so the class above is a read of the body and not a blanket change.
    let fixture = Fixture::start(vec![
        Answer::Status {
            code: 400,
            body: BAD_PARAM_BODY,
            retry_after: None,
        },
        Answer::Stream,
    ])
    .await;
    let error = run(&fixture).await.expect_err("a 400 is a failure");
    assert_eq!(error.class, ProviderErrorClass::RequestRejected);
    assert_eq!(fixture.requests(), 1);
}
