//! Whether a failed model request is worth asking again, and how long to wait.
//!
//! Three seams, all pure so they can be asserted without a network:
//!
//! * [`classify_status`] turns an HTTP status (plus its `Retry-After`) into a
//!   [`ProviderErrorClass`] and the wait the endpoint asked for. The
//!   classification used to live inline in the send path, where "is a 400 worth
//!   repeating?" was a question nothing could ask and no test could reach.
//! * [`classify_failure`] is that, with the body in hand: a quota that ran out and a
//!   content refusal are conditions *inside* the body, and both arrive on statuses
//!   that mean something else.
//! * [`RetryPolicy::decide`] is the bounded answer: retries are capped, the local
//!   delay is exponential with symmetric jitter, and a `Retry-After` inside the
//!   cap is honoured exactly.
//!
//! Which classes may be repeated is [`ProviderErrorClass::is_retryable`], so the
//! transient set is declared once, in the type, rather than re-derived at each
//! call site.

use std::time::{Duration, SystemTime, UNIX_EPOCH};

use pet_kernel::ports::ProviderErrorClass;

/// What one HTTP status means for this request.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StatusVerdict {
    /// The class the status maps to.
    pub class: ProviderErrorClass,
    /// How long the endpoint asked us to wait (`Retry-After`), when it said so in
    /// a form we could read. Deliberately unbounded: whether we are willing to
    /// sit through that long is the policy's decision, not the parser's.
    pub retry_after: Option<Duration>,
}

/// One failed attempt: what it was, and how long the endpoint asked us to wait.
#[derive(Clone, Debug, PartialEq)]
pub struct AttemptFailure {
    pub class: ProviderErrorClass,
    pub retry_after: Option<Duration>,
    /// The text an error exit would carry. It is not redacted here; every exit
    /// still goes through the adapter's single redacting constructor.
    pub message: String,
    /// Which step of the attempt produced this failure (H0-A20). Carried as a field,
    /// not only as the message's prefix, so the error that reaches the caller can say
    /// which step it was without anyone parsing prose.
    pub stage: pet_kernel::ports::ProviderErrorStage,
}

/// The class an HTTP status maps to.
///
/// 401/403 are the credential, 429 is a rate limit, 5xx is the endpoint failing on
/// its own side, and any other 4xx is a verdict on this request. Anything else
/// (a 1xx/3xx that reached us instead of being resolved, a code outside the
/// defined range) is not an answer to our request at all and is treated as a
/// protocol problem — which, like the other verdicts, is never retried.
pub fn status_class(status: u16) -> ProviderErrorClass {
    match status {
        401 | 403 => ProviderErrorClass::Auth,
        429 => ProviderErrorClass::RateLimited,
        400..=499 => ProviderErrorClass::RequestRejected,
        500..=599 => ProviderErrorClass::ServerError,
        _ => ProviderErrorClass::Protocol,
    }
}

/// Classifies a non-success HTTP status together with its `Retry-After` header.
pub fn classify_status(status: u16, retry_after: Option<&str>) -> StatusVerdict {
    classify_status_at(status, retry_after, SystemTime::now())
}

/// [`classify_status`] against an explicit clock, so a header date can be tested
/// without depending on when the test runs.
pub fn classify_status_at(
    status: u16,
    retry_after: Option<&str>,
    now: SystemTime,
) -> StatusVerdict {
    StatusVerdict {
        class: status_class(status),
        retry_after: retry_after.and_then(|value| parse_retry_after(value, now)),
    }
}

/// The `error.code`/`error.type`/`error.status` values that mean "this account cannot
/// pay for another request", as endpoints spell them.
///
/// Compared exactly against a lowercased field, never as a substring of the message:
/// a body that *talks about* quota in prose is not a quota verdict, and a `contains`
/// would turn "your quota is fine" into a terminal failure.
const QUOTA_CONDITIONS: &[&str] = &[
    "insufficient_quota",
    "quota_exceeded",
    "billing_hard_limit_reached",
    "billing_not_active",
];

/// The same three fields' values that mean "the endpoint refused the content".
const CONTENT_POLICY_CONDITIONS: &[&str] = &[
    "content_policy_violation",
    "content_filter",
    "content_policy_error",
];

/// The condition an error body names, when it names one of the two that the status
/// line cannot express.
///
/// An exhausted quota and a content refusal both reach us on statuses that already
/// mean something else — 429 ("less traffic, come back") and 400 ("this request is
/// malformed") — so classifying by status alone reports a bill as congestion and a
/// policy refusal as a bad parameter. The condition codes live in the body, and these
/// are the only two families this reads.
///
/// Three rules, and they are all about not guessing:
///
/// * the body must parse as JSON. A prose body, an empty one and a truncated one are
///   all `None`, which leaves the caller with the verdict it would have had before
///   this function existed. There is deliberately no fallback to searching the text:
///   a status line is a fact and a substring match is a guess.
/// * only `error.code`, `error.type` and `error.status` are read (the last is Gemini's
///   name for the same string; Anthropic repeats the code in `error.type` under its
///   top-level `{"type":"error"}`). A field that is not a string is not a code.
/// * the value must equal one of [`QUOTA_CONDITIONS`] or [`CONTENT_POLICY_CONDITIONS`]
///   after lowercasing. Everything else — `invalid_request_error`,
///   `rate_limit_error`, a vendor we have never seen — is the caller's status-based
///   problem to classify.
///
/// It reads the body alone: the status is [`classify_failure`]'s half of the question,
/// and a verdict that could quietly depend on both would make "the body named a
/// condition" and "the status let us believe it" the same statement.
pub fn class_from_error_body(body: &str) -> Option<ProviderErrorClass> {
    let parsed: serde_json::Value = serde_json::from_str(body).ok()?;
    let error = parsed.get("error")?;
    for field in ["code", "type", "status"] {
        let Some(code) = error.get(field).and_then(|value| value.as_str()) else {
            continue;
        };
        let code = code.to_ascii_lowercase();
        if QUOTA_CONDITIONS.contains(&code.as_str()) {
            return Some(ProviderErrorClass::QuotaExhausted);
        }
        if CONTENT_POLICY_CONDITIONS.contains(&code.as_str()) {
            return Some(ProviderErrorClass::ContentFiltered);
        }
    }
    None
}

/// Classifies a failed response from its body first and its status second.
///
/// A condition code in the body wins over the status, because the status is the one
/// that is ambiguous: some endpoints spell an exhausted quota 429 and some spell it
/// 400, and a content refusal rides on the same 400 a malformed parameter does. When
/// the body names neither, or cannot be read, this is [`classify_status`] exactly —
/// same class, same `Retry-After` parse, same retry decision as before.
///
/// `retry_after` keeps the meaning it has in [`classify_status`]: it is parsed and
/// carried, and whether anything acts on it is [`RetryPolicy::decide`]'s call, which
/// asks [`ProviderErrorClass::is_retryable`] first. That is why a `Retry-After` next
/// to an exhausted quota stays a number nothing waits on.
pub fn classify_failure(status: u16, retry_after: Option<&str>, body: &str) -> StatusVerdict {
    let verdict = classify_status(status, retry_after);
    match class_from_error_body(body) {
        Some(class) => StatusVerdict { class, ..verdict },
        None => verdict,
    }
}

/// Whether a failed `send` produced anything the endpoint could have answered.
///
/// A connect failure, a timeout and a request body that died in flight are all
/// "the request never reached a verdict" and stay [`ProviderErrorClass::Transport`],
/// which is retryable. Anything else a `send` can fail with (an unusable base URL,
/// a malformed header) is our own fault: repeating it asks the same broken
/// question again, so it is `Internal` and given up immediately.
pub fn send_failure_class(connect: bool, timeout: bool, body: bool) -> ProviderErrorClass {
    if connect || timeout || body {
        ProviderErrorClass::Transport
    } else {
        ProviderErrorClass::Internal
    }
}

/// Reads a `Retry-After` header: delta-seconds (`Retry-After: 1`) or an
/// HTTP-date (`Retry-After: Sun, 06 Nov 1994 08:49:37 GMT`).
///
/// A value we cannot read is `None`, not an error: the policy then falls back to
/// its own backoff, so a malformed header costs its hint and nothing else. A date
/// already in the past is a zero wait rather than a negative one.
pub fn parse_retry_after(value: &str, now: SystemTime) -> Option<Duration> {
    let value = value.trim();
    if value.is_empty() {
        return None;
    }
    if value.bytes().all(|byte| byte.is_ascii_digit()) {
        // A number too large for `u64` is a value we cannot act on; the policy's
        // own cap is the fallback, not a panic.
        return value.parse::<u64>().ok().map(Duration::from_secs);
    }
    let at = parse_http_date(value)?;
    Some(at.duration_since(now).unwrap_or(Duration::ZERO))
}

/// Parses an IMF-fixdate (`Sun, 06 Nov 1994 08:49:37 GMT`).
///
/// Only the preferred spelling is accepted. The two obsolete forms (RFC 850 and
/// asctime) are legal to *send* but this is the receiving side of a header we can
/// live without: an unreadable value falls back to the local backoff.
fn parse_http_date(value: &str) -> Option<SystemTime> {
    let (weekday, rest) = value.split_once(',')?;
    if !matches!(
        weekday.trim(),
        "Mon" | "Tue" | "Wed" | "Thu" | "Fri" | "Sat" | "Sun"
    ) {
        return None;
    }
    let mut parts = rest.split_whitespace();
    let day: u32 = parts.next()?.parse().ok()?;
    let month = month_number(parts.next()?)?;
    let year: i64 = parts.next()?.parse().ok()?;
    let clock = parts.next()?;
    if parts.next()? != "GMT" || parts.next().is_some() {
        return None;
    }
    let mut clock_parts = clock.split(':');
    let hour: u32 = clock_parts.next()?.parse().ok()?;
    let minute: u32 = clock_parts.next()?.parse().ok()?;
    let second: u32 = clock_parts.next()?.parse().ok()?;
    if clock_parts.next().is_some()
        || day == 0
        || day > days_in_month(year, month)
        || hour > 23
        || minute > 59
        || second > 60
        // HTTP dates are always GMT and always four digits. Rejecting the rest
        // keeps a stray local-time date from silently shifting the wait.
        || year < 1601
    {
        return None;
    }
    let days = days_from_civil(year, month, day);
    let seconds =
        days * 86_400 + i64::from(hour) * 3_600 + i64::from(minute) * 60 + i64::from(second);
    let seconds = u64::try_from(seconds).ok()?;
    Some(UNIX_EPOCH + Duration::from_secs(seconds))
}

fn month_number(name: &str) -> Option<u32> {
    const MONTHS: [&str; 12] = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];
    MONTHS
        .iter()
        .position(|month| *month == name)
        .map(|index| index as u32 + 1)
}

/// `31 Feb` is not a date, and a civil-calendar conversion would happily turn it
/// into one, so the day is checked against its own month first.
fn days_in_month(year: i64, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        _ => {
            let leap = (year % 4 == 0 && year % 100 != 0) || year % 400 == 0;
            if leap {
                29
            } else {
                28
            }
        }
    }
}

/// Days since 1970-01-01 for a proleptic Gregorian date (Hinnant's civil
/// algorithm). The epoch is the only thing the header needs, and this avoids a
/// date-library dependency for one header.
fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = if year >= 0 { year } else { year - 399 } / 400;
    let year_of_era = year - era * 400;
    let shifted_month = (i64::from(month) + 9) % 12;
    let day_of_year = (153 * shifted_month + 2) / 5 + i64::from(day) - 1;
    let day_of_era = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    era * 146_097 + day_of_era - 719_468
}

/// The policy's answer to one failed attempt.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RetryDecision {
    /// Sleep this long, then send the request again.
    RetryAfter(Duration),
    /// Do not send the request again; report the failure as it stands.
    GiveUp,
}

/// How many times to ask again, and how long to wait between asks.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct RetryPolicy {
    /// Retries *after* the first request: three means at most four requests.
    pub max_retries: u32,
    /// The wait before the first retry; it doubles per retry.
    pub initial_delay: Duration,
    /// The longest wait this policy will sit through, and the largest
    /// `Retry-After` it is willing to honour.
    pub max_delay: Duration,
    /// Symmetric fraction of the local delay that is randomized. `0.1` spreads
    /// each wait over ±10 % so clients that failed together do not come back
    /// together.
    pub jitter_ratio: f64,
}

impl Default for RetryPolicy {
    fn default() -> RetryPolicy {
        RetryPolicy {
            max_retries: 3,
            initial_delay: Duration::from_millis(500),
            max_delay: Duration::from_secs(10),
            jitter_ratio: 0.1,
        }
    }
}

impl RetryPolicy {
    /// What to do after a failed attempt, given the class, how many retries are
    /// already spent, the endpoint's own `Retry-After` (when it sent a readable
    /// one) and a jitter sample in `[0, 1)`.
    ///
    /// `sample` is a parameter rather than a clock read so the decision is
    /// reproducible in a test; production passes [`RetryPolicy::clock_sample`].
    pub fn decide(
        &self,
        class: ProviderErrorClass,
        retries_used: u32,
        retry_after: Option<Duration>,
        sample: f64,
    ) -> RetryDecision {
        if !class.is_retryable() || retries_used >= self.max_retries {
            return RetryDecision::GiveUp;
        }
        if let Some(asked) = retry_after {
            // The endpoint knows its own backlog better than we do, so a header
            // wins over our backoff — provided it fits inside the cap. A server
            // asking for longer than we are willing to wait is telling us the
            // request will not work soon; retrying early would be exactly the
            // load it is trying to shed, so we stop instead.
            return if asked > self.max_delay {
                RetryDecision::GiveUp
            } else {
                RetryDecision::RetryAfter(asked)
            };
        }
        RetryDecision::RetryAfter(self.local_delay(retries_used, sample))
    }

    /// Exponential backoff for the `retries_used`-th retry, jittered
    /// symmetrically and hard-capped at [`RetryPolicy::max_delay`].
    pub fn local_delay(&self, retries_used: u32, sample: f64) -> Duration {
        let doublings = retries_used.min(16);
        let base = self
            .initial_delay
            .saturating_mul(1u32 << doublings)
            .min(self.max_delay);
        let spread = self.jitter_ratio.clamp(0.0, 1.0);
        let sample = sample.clamp(0.0, 1.0);
        let factor = 1.0 + spread * (2.0 * sample - 1.0);
        let millis = (base.as_secs_f64() * 1_000.0 * factor).max(0.0);
        Duration::from_millis(millis as u64).min(self.max_delay)
    }

    /// A jitter sample from the clock: any value in `[0, 1)` will do, and the
    /// point is only that two clients failing in the same instant do not retry in
    /// the same instant.
    pub fn clock_sample() -> f64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|elapsed| f64::from(elapsed.subsec_nanos()) / 1e9)
            .unwrap_or(0.5)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn at(seconds: i64) -> SystemTime {
        UNIX_EPOCH + Duration::from_secs(u64::try_from(seconds).expect("non-negative"))
    }

    #[test]
    fn statuses_split_into_the_classes_that_decide_retries() {
        // 429 / 5xx / nothing-arrived are the transient three; everything else is
        // a verdict on this request.
        assert_eq!(status_class(429), ProviderErrorClass::RateLimited);
        for status in [500, 502, 503, 504, 599] {
            assert_eq!(
                status_class(status),
                ProviderErrorClass::ServerError,
                "{status}"
            );
        }
        for status in [400, 404, 409, 422, 499] {
            assert_eq!(
                status_class(status),
                ProviderErrorClass::RequestRejected,
                "{status}"
            );
        }
        assert_eq!(status_class(401), ProviderErrorClass::Auth);
        assert_eq!(status_class(403), ProviderErrorClass::Auth);
        for status in [204, 301, 100, 600] {
            assert_eq!(
                status_class(status),
                ProviderErrorClass::Protocol,
                "{status}"
            );
        }
        assert!(ProviderErrorClass::RateLimited.is_retryable());
        assert!(ProviderErrorClass::ServerError.is_retryable());
        assert!(ProviderErrorClass::Transport.is_retryable());
        assert!(!ProviderErrorClass::RequestRejected.is_retryable());
        assert!(!ProviderErrorClass::Auth.is_retryable());
        assert!(!ProviderErrorClass::Protocol.is_retryable());
        // The model's own output being unusable is not a transient endpoint failure: its
        // one bounded retry is the turn's, with a note (D4.5-PROTOCOL-RETRY).
        assert!(!ProviderErrorClass::MalformedToolCall.is_retryable());
        assert!(!ProviderErrorClass::Cancelled.is_retryable());
        assert!(!ProviderErrorClass::Internal.is_retryable());
        // The two conditions that ride on a retryable *status* without being a
        // retryable *condition*: waiting does not refill an account, and re-sending a
        // refused prompt asks the same question again.
        assert!(!ProviderErrorClass::QuotaExhausted.is_retryable());
        assert!(!ProviderErrorClass::ContentFiltered.is_retryable());
    }

    #[test]
    fn a_retry_after_of_seconds_is_read_as_seconds() {
        assert_eq!(parse_retry_after("1", at(0)), Some(Duration::from_secs(1)));
        assert_eq!(
            parse_retry_after("  120 ", at(0)),
            Some(Duration::from_secs(120))
        );
        // Unreadable values are not fatal: they cost the hint, not the request.
        for value in ["", "  ", "-1", "1.5", "soon", "0x10"] {
            assert_eq!(parse_retry_after(value, at(0)), None, "{value:?}");
        }
        // A number too large for the clock is still "we cannot act on it".
        assert_eq!(parse_retry_after("99999999999999999999999", at(0)), None);
    }

    #[test]
    fn a_retry_after_date_is_read_against_the_clock() {
        // RFC 7231's own example: Sun, 06 Nov 1994 08:49:37 GMT = 784 111 777.
        assert_eq!(
            parse_http_date("Sun, 06 Nov 1994 08:49:37 GMT"),
            Some(at(784_111_777))
        );
        assert_eq!(
            parse_retry_after("Sun, 06 Nov 1994 08:49:37 GMT", at(784_111_777 - 30)),
            Some(Duration::from_secs(30))
        );
        // A date already gone is zero, never negative.
        assert_eq!(
            parse_retry_after("Sun, 06 Nov 1994 08:49:37 GMT", at(784_111_777 + 30)),
            Some(Duration::ZERO)
        );
        for value in [
            "Sun, 06 Nov 1994 08:49:37",      // no zone
            "Sunday, 06-Nov-94 08:49:37 GMT", // obsolete form
            "Sun, 31 Feb 1994 08:49:37 GMT",  // impossible day
            "Sun, 06 Foo 1994 08:49:37 GMT",  // not a month
            "Sun, 06 Nov 1994 25:49:37 GMT",  // impossible hour
        ] {
            assert_eq!(parse_http_date(value), None, "{value:?}");
        }
        // The leap-year boundary is where a hand-rolled civil calendar breaks.
        assert_eq!(
            parse_retry_after("Thu, 01 Jan 1970 00:00:00 GMT", at(0)),
            Some(Duration::ZERO)
        );
        assert_eq!(
            parse_retry_after("Tue, 29 Feb 2000 00:00:00 GMT", at(0)),
            Some(Duration::from_secs(951_782_400))
        );
        assert_eq!(
            parse_retry_after("Sat, 01 Jan 2000 00:00:00 GMT", at(0)),
            Some(Duration::from_secs(946_684_800))
        );
    }

    #[test]
    fn classifying_a_status_carries_the_header_through() {
        let verdict = classify_status_at(429, Some("2"), at(0));
        assert_eq!(verdict.class, ProviderErrorClass::RateLimited);
        assert_eq!(verdict.retry_after, Some(Duration::from_secs(2)));
        let verdict = classify_status_at(503, None, at(0));
        assert_eq!(verdict.class, ProviderErrorClass::ServerError);
        assert_eq!(verdict.retry_after, None);
        // An unreadable header does not lose the class.
        let verdict = classify_status_at(429, Some("nonsense"), at(0));
        assert_eq!(verdict.class, ProviderErrorClass::RateLimited);
        assert_eq!(verdict.retry_after, None);
    }

    #[test]
    fn a_send_failure_is_retryable_only_when_nothing_was_answered() {
        for (connect, timeout, body) in [
            (true, false, false),
            (false, true, false),
            (false, false, true),
        ] {
            assert_eq!(
                send_failure_class(connect, timeout, body),
                ProviderErrorClass::Transport
            );
        }
        // Our own bug: nothing about repeating it is different.
        assert_eq!(
            send_failure_class(false, false, false),
            ProviderErrorClass::Internal
        );
    }

    #[test]
    fn the_default_policy_is_the_documented_one() {
        let policy = RetryPolicy::default();
        assert_eq!(policy.max_retries, 3);
        assert_eq!(policy.initial_delay, Duration::from_millis(500));
        assert_eq!(policy.max_delay, Duration::from_secs(10));
    }

    #[test]
    fn verdicts_and_non_transient_classes_are_never_retried() {
        let policy = RetryPolicy::default();
        for class in [
            ProviderErrorClass::RequestRejected,
            ProviderErrorClass::Auth,
            ProviderErrorClass::Protocol,
            ProviderErrorClass::Cancelled,
            ProviderErrorClass::Internal,
            ProviderErrorClass::QuotaExhausted,
            ProviderErrorClass::ContentFiltered,
        ] {
            assert_eq!(
                policy.decide(class, 0, None, 0.5),
                RetryDecision::GiveUp,
                "{class:?}"
            );
        }
        // Positive control: the same call on a transient class does retry.
        assert_eq!(
            policy.decide(ProviderErrorClass::ServerError, 0, None, 0.5),
            RetryDecision::RetryAfter(Duration::from_millis(500))
        );
    }

    #[test]
    fn retries_are_capped_and_the_cap_counts_retries_not_attempts() {
        let policy = RetryPolicy::default();
        let last = policy.max_retries - 1;
        assert!(matches!(
            policy.decide(ProviderErrorClass::Transport, last, None, 0.5),
            RetryDecision::RetryAfter(_)
        ));
        assert_eq!(
            policy.decide(ProviderErrorClass::Transport, policy.max_retries, None, 0.5),
            RetryDecision::GiveUp,
            "the fourth retry does not exist"
        );
    }

    #[test]
    fn the_local_delay_doubles_and_stops_at_the_cap() {
        let policy = RetryPolicy::default();
        // sample 0.5 is the middle of the jitter range: no spread at all.
        assert_eq!(policy.local_delay(0, 0.5), Duration::from_millis(500));
        assert_eq!(policy.local_delay(1, 0.5), Duration::from_secs(1));
        assert_eq!(policy.local_delay(2, 0.5), Duration::from_secs(2));
        assert_eq!(policy.local_delay(3, 0.5), Duration::from_secs(4));
        // 500ms × 2^5 = 16s, capped.
        assert_eq!(policy.local_delay(5, 0.5), policy.max_delay);
        assert_eq!(policy.local_delay(40, 0.5), policy.max_delay);
    }

    #[test]
    fn jitter_stays_symmetric_and_inside_the_cap() {
        let policy = RetryPolicy::default();
        let low = policy.local_delay(2, 0.0);
        let high = policy.local_delay(2, 1.0);
        assert_eq!(low, Duration::from_millis(1_800), "2s − 10 %");
        assert_eq!(high, Duration::from_millis(2_200), "2s + 10 %");
        // At the cap the spread cannot push the wait past it.
        assert_eq!(policy.local_delay(9, 1.0), policy.max_delay);
        // A sample outside the range is clamped, not trusted.
        assert_eq!(policy.local_delay(2, -3.0), low);
        assert_eq!(policy.local_delay(2, 7.0), high);
        // And the production sample is a legal one.
        let sample = RetryPolicy::clock_sample();
        assert!((0.0..1.0).contains(&sample), "{sample}");
    }

    #[test]
    fn a_retry_after_inside_the_cap_is_honoured_exactly() {
        let policy = RetryPolicy::default();
        assert_eq!(
            policy.decide(
                ProviderErrorClass::RateLimited,
                0,
                Some(Duration::from_secs(1)),
                0.5
            ),
            RetryDecision::RetryAfter(Duration::from_secs(1)),
            "the header wins over the 500ms local delay"
        );
        // Exactly at the cap is still inside it.
        assert_eq!(
            policy.decide(
                ProviderErrorClass::RateLimited,
                0,
                Some(policy.max_delay),
                0.5
            ),
            RetryDecision::RetryAfter(policy.max_delay)
        );
    }

    #[test]
    fn a_retry_after_beyond_the_cap_stops_the_retries() {
        // Asking us to wait an hour is a "not soon" answer; retrying at our own
        // 500ms would be the load the header is trying to shed.
        let policy = RetryPolicy::default();
        assert_eq!(
            policy.decide(
                ProviderErrorClass::RateLimited,
                0,
                Some(policy.max_delay + Duration::from_secs(1)),
                0.5
            ),
            RetryDecision::GiveUp
        );
    }
}
