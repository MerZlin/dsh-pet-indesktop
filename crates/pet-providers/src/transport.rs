//! The two caller-owned bounds one model call has, as one implementation (H0-A10, H0-A11).
//!
//! A retry inside an adapter is a request on the wire, so the caller's request ceiling is
//! what a retry spends, and the caller's deadline is the clock the whole call — retries and
//! backoff waits included — runs on. Both facts are properties of the *call*, not of a
//! protocol, so they live here instead of being re-derived inside each adapter's loop.
//!
//! What is deliberately **not** here: how a request is sent, how an answer is decoded, and
//! what an error says. Those differ between protocols; the bookkeeping does not.
//!
//! The four adapters share the POST submission point, redirect policy, retry loop,
//! and body reuse rules ([`Bodies`]).

use std::collections::HashSet;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::time::Duration;

type WaitFn = dyn Fn(Duration) -> Pin<Box<dyn Future<Output = ()> + Send>> + Send + Sync;

#[derive(Clone)]
pub struct RetryWaiter {
    wait: Arc<WaitFn>,
}

impl RetryWaiter {
    pub fn new(
        wait: impl Fn(Duration) -> Pin<Box<dyn Future<Output = ()> + Send>> + Send + Sync + 'static,
    ) -> Self {
        Self {
            wait: Arc::new(wait),
        }
    }

    pub async fn wait(&self, duration: Duration) {
        (self.wait)(duration).await
    }

    pub fn real() -> Self {
        Self::new(|duration| Box::pin(tokio::time::sleep(duration)))
    }
}

impl Default for RetryWaiter {
    fn default() -> Self {
        Self::real()
    }
}

use serde_json::Value;

use pet_kernel::ports::{
    ProviderError, ProviderErrorClass, ProviderErrorStage, ProviderRequest, SentAttempt, Usage,
    ATTEMPT_LEDGER,
};
use pet_kernel::redact::redact_secrets;
use tokio::time::Instant;

use crate::retry::{send_failure_class, AttemptFailure, RetryDecision, RetryPolicy};

tokio::task_local! {
    static RETRY_WAITER: RetryWaiter;
}

/// Scopes a retry waiter for one call: every backoff taken inside `future` waits on
/// `waiter` instead of the wall clock.
pub async fn with_retry_waiter<T>(waiter: RetryWaiter, future: impl Future<Output = T>) -> T {
    RETRY_WAITER.scope(waiter, future).await
}

/// The one place a retry's backoff is spent.
///
/// A call inside [`with_retry_waiter`] waits on the waiter it was scoped with, which is how
/// a test drives the retry path on a virtual clock. Outside such a scope — every production
/// call, since no adapter scopes one — the wait is [`RetryWaiter::real`], so a retry still
/// costs the wall-clock backoff it always did.
#[cfg(feature = "retry")]
async fn wait_retry(duration: Duration) {
    if let Ok(waiter) = RETRY_WAITER.try_with(|waiter| waiter.clone()) {
        waiter.wait(duration).await;
    } else {
        RetryWaiter::real().wait(duration).await;
    }
}

/// Builds the HTTP client for model requests.
///
/// A zero timeout means "no whole-request absolute timeout": a healthy streaming response
/// is bounded by the loop's stream-idle watchdog and explicit turn wall clock, never by a
/// hidden reqwest total timeout that would cut a live stream. A non-zero timeout is an
/// explicit per-request cap and is installed as the client's total timeout as before.
pub fn model_client(timeout: Duration) -> Option<reqwest::Client> {
    let builder = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never());
    let builder = if timeout.is_zero() {
        builder
    } else {
        builder.timeout(timeout)
    };
    builder.build().ok()
}

pub fn send_failure(error: reqwest::Error) -> AttemptFailure {
    let stage = if error.is_timeout() {
        ProviderErrorStage::Timeout
    } else {
        ProviderErrorStage::Header
    };
    AttemptFailure {
        class: send_failure_class(error.is_redirect()),
        retry_after: None,
        message: staged_failure(stage, error.without_url()),
        stage,
    }
}

/// The JSON for one dispatch and whether a redirect may replay it.
///
/// The second field is a fact about the *body*, not about the adapter: a body built from
/// material the caller re-read for this attempt is only correct for this attempt. Handing
/// such a body to a redirect, or to any other replay the transport does on its own, sends
/// the same bytes again after the re-read that made them acceptable has been left behind —
/// and does it as a POST the caller's attempt ledger never saw (B2).
pub struct AttemptBody {
    json: Arc<Value>,
    must_not_be_replayed: bool,
}

impl AttemptBody {
    /// The JSON to send.
    pub fn json(&self) -> &Value {
        self.json.as_ref()
    }

    /// Whether this body may only travel on a request the adapter itself asked for.
    pub fn must_not_be_replayed(&self) -> bool {
        self.must_not_be_replayed
    }
}

/// The body one call sends, and the only place a re-encode is decided.
///
/// Two facts drive it, and both come from the caller's refresh hook rather than from a
/// counter here: a request the hook never touches is encoded **once** and re-used across
/// attempts, and only a body the hook says carries freshly re-read material is encoded
/// again (per attempt), as is a non-live request changed by the hook. Encoding a request twice is not free — for the adapters whose
/// encoding decides which captured signatures may be replayed, a second pass records a
/// second decision about the same material — so "re-encode on every retry" is a change to
/// the replay plan, not just a little extra work (I2).
pub struct Bodies {
    encoded: Option<Arc<Value>>,
    live: bool,
    encoded_request: Option<ProviderRequest>,
}

impl Bodies {
    /// `seeded` is the body a caller already encoded before the call; `None` means the
    /// first attempt's hook has not produced one yet.
    pub fn new(seeded: Option<Value>) -> Bodies {
        Bodies {
            encoded: seeded.map(Arc::new),
            live: false,
            encoded_request: None,
        }
    }

    /// Prepares this attempt's body, or the reason it cannot be built.
    ///
    /// Runs **before** the attempt is claimed: a body that cannot be built locally never
    /// reaches the wire, so it spends no attempt and is not reported as a request the
    /// endpoint refused (I2). `Err` is the encoder's own sentence; the adapter turns it
    /// into its construction-stage error.
    pub fn prepare(
        &mut self,
        request: &mut ProviderRequest,
        refresh: Option<fn(&mut ProviderRequest) -> bool>,
        encode: impl FnOnce(&ProviderRequest) -> Result<Value, String>,
        redirect: bool,
    ) -> Result<AttemptBody, String> {
        let live = refresh.is_some_and(|refresh| refresh(request));
        if redirect
            && (live
                || self.live
                || self.encoded.is_none()
                || (refresh.is_some() && self.encoded_request.as_ref() != Some(request)))
        {
            return Err(
                "the reviewed request changed before the redirect; the next POST was not sent"
                    .into(),
            );
        }
        // Re-encode when there is nothing yet, on every attempt whose body carries freshly
        // re-read material, and once on the attempt where that material stopped being live
        // — that last body was built from a block the authority no longer offers.
        if !redirect
            && (self.encoded.is_none()
                || live
                || self.live
                || (refresh.is_some() && self.encoded_request.as_ref() != Some(request)))
        {
            self.live = live;
            self.encoded = Some(Arc::new(encode(request)?));
            self.encoded_request = refresh.map(|_| request.clone());
        }
        let json = Arc::clone(self.encoded.as_ref().expect("encoded above"));
        Ok(AttemptBody {
            json,
            must_not_be_replayed: live,
        })
    }
}

/// The refusal one attempt gets when the endpoint answered with a redirect.
///
/// A `307`/`308` answers a POST with "send these same bytes somewhere else", and this
/// transport can follow only when it is safe — a replay a body re-read for one
/// attempt may not have. One sentence for all four adapters: two spellings of it would read
/// as two rules.
fn redirect_refusal(status: reqwest::StatusCode) -> AttemptFailure {
    let message = staged_failure(
        ProviderErrorStage::Header,
        format!(
            "the endpoint answered {status} and asked this request to go elsewhere; this \
             body was built from material re-read for this attempt, and following the \
             redirect would send the same bytes to another URL without that re-read, so the \
             redirect was not followed and no second request was made"
        ),
    );
    AttemptFailure {
        // A verdict on this request, not a condition to wait out: the same bytes would be
        // redirected again, so a retry would only spend the caller's budget.
        class: ProviderErrorClass::RequestRejected,
        retry_after: None,
        message,
        stage: ProviderErrorStage::Header,
    }
}

/// The sentence a request gets when the caller's own budget allowed zero attempts.
///
/// One sentence, two adapters: the fact is about the caller's ledger, and two spellings of
/// it would read as two different rules.
pub const NO_ATTEMPT_ALLOWED: &str =
    "this request was allowed no HTTP attempt: the caller's request budget had nothing \
     left, so nothing was sent";

/// What one raced attempt produced.
///
/// The three ways an attempt can end without a response are named rather than folded into
/// one error, because they carry different facts: a cancellation is the caller's, a
/// deadline is the bound being spent, and a failure is the endpoint's.
pub enum AttemptStep {
    Response(reqwest::Response),
    Failed(AttemptFailure),
    Refused(ProviderError),
    Cancelled,
    Deadline,
}

/// What to do after an attempt failed.
pub enum AfterFailure {
    /// Ask again after this wait: the class is transient, the caller's budget can pay for
    /// one more request, and the wait fits inside what is left of the deadline.
    Retry(Duration),
    /// Give up with the failure already in hand.
    GiveUp,
    /// The wait would outlive the deadline, so the deadline is the answer instead of
    /// sleeping through the last milliseconds of a spent budget.
    Deadline,
}

/// The attempt ledger for one `Provider::stream` call.
pub struct AttemptBudget {
    policy: RetryPolicy,
    /// How many HTTP requests this call may make.
    allowed: u32,
    made: u32,
    retries_used: u32,
    deadline: Option<Instant>,
    deadline_ms: u64,
}

impl AttemptBudget {
    /// Plans the call from the request's own bounds.
    ///
    /// `None` means the caller allowed nothing: no request may be sent, and the adapter
    /// refuses with [`NO_ATTEMPT_ALLOWED`] rather than sending one anyway.
    pub fn plan(attempts_remaining: u32, deadline_ms: Option<u64>) -> Option<AttemptBudget> {
        let policy = RetryPolicy::default();
        let allowed = attempts_remaining.min(policy.max_retries.saturating_add(1));
        if allowed == 0 {
            return None;
        }
        let deadline_ms = deadline_ms.unwrap_or(0);
        let deadline = if deadline_ms > 0 {
            Some(Instant::now() + Duration::from_millis(deadline_ms))
        } else {
            None
        };
        Some(AttemptBudget {
            policy,
            allowed,
            made: 0,
            retries_used: 0,
            deadline,
            deadline_ms,
        })
    }

    /// Claims the next attempt immediately before the first poll of send. This is a
    /// submission, not proof that the endpoint received it.
    ///
    /// `false` means the budget is spent. The loops also check before calling, so this is
    /// the guard that a future edit cannot bypass.
    pub fn begin(&mut self) -> bool {
        if self.made >= self.allowed {
            return false;
        }
        self.made += 1;
        true
    }

    pub fn made(&self) -> u32 {
        self.made
    }

    pub fn allowed(&self) -> u32 {
        self.allowed
    }

    pub fn deadline(&self) -> Option<Instant> {
        self.deadline
    }

    pub fn deadline_ms(&self) -> u64 {
        self.deadline_ms
    }

    /// The `select!` arm a call races its own clock on.
    ///
    /// Written out so "no deadline" can sit inside a `select!` beside a real one instead of
    /// needing a second copy of the loop.
    pub async fn until_deadline(&self) {
        sleep_until(self.deadline).await
    }

    /// The decision after one failed attempt: retry, give up, or run out of clock.
    pub fn after_failure(&mut self, failure: &AttemptFailure) -> AfterFailure {
        let decision = self.policy.decide(
            failure.class,
            self.retries_used,
            failure.retry_after,
            RetryPolicy::clock_sample(),
        );
        let RetryDecision::RetryAfter(wait) = decision else {
            return AfterFailure::GiveUp;
        };
        // A retry that the caller's budget cannot pay for is not a retry: the failure
        // already in hand is the answer.
        if self.made >= self.allowed {
            return AfterFailure::GiveUp;
        }
        if let Some(at) = self.deadline {
            let left = at.saturating_duration_since(Instant::now());
            if wait >= left {
                return AfterFailure::Deadline;
            }
        }
        self.retries_used += 1;
        AfterFailure::Retry(wait)
    }
}

/// Awaits an optional instant, forever when there is none.
pub async fn sleep_until(at: Option<Instant>) {
    match at {
        Some(at) => tokio::time::sleep_until(at).await,
        None => std::future::pending().await,
    }
}

/// The one place this module builds a `ProviderError`, so a text that came off the wire
/// cannot reach a log line, an event or the UI with a credential still inside it.
///
/// The adapters keep their own `failed()` because each of them owns exactly one exit (the
/// guard in `openai.rs`/`anthropic.rs`/`gemini.rs` counts it); what lives here is the exit
/// the *call* owns rather than the protocol — the budget, the deadline, and giving up.
fn exit(api_key: &str, class: ProviderErrorClass, text: impl Into<String>) -> ProviderError {
    ProviderError::new(class, redact_secrets(&text.into(), api_key))
}

/// A failure that names the step it came from, what had already been measured, and how much
/// of the caller's request budget it spent (H0-A10, H0-A20).
pub fn failed_at(
    api_key: &str,
    class: ProviderErrorClass,
    stage: ProviderErrorStage,
    observed: &Usage,
    attempts: u32,
    text: impl Into<String>,
) -> ProviderError {
    exit(api_key, class, text)
        .with_stage(stage)
        .with_observed_usage(observed)
        .with_attempts(attempts)
}

/// The error for a call whose own deadline ran out (H0-A11).
///
/// Its own constructor because the fact is different from every other timeout: the endpoint
/// is not at fault, the caller's bound was reached, and the loop has a separate branch for
/// it (`ModelCall::TimedOut`) so the reason code stays a budget fact instead of turning into
/// `provider_error`. One sentence, every adapter: two spellings of it would read as two
/// different rules.
pub fn deadline_error(
    api_key: &str,
    deadline_ms: u64,
    observed: &Usage,
    attempts: u32,
) -> ProviderError {
    exit(
        api_key,
        ProviderErrorClass::Transport,
        with_observed_usage(
            staged_failure(
                ProviderErrorStage::Timeout,
                format!(
                    "the caller's own deadline of {deadline_ms} ms ran out before this \
                     request finished; the request was abandoned at that bound, so nothing \
                     from it was used (an attempt on the wire was dropped with its \
                     connection)"
                ),
            ),
            observed,
        ),
    )
    .with_stage(ProviderErrorStage::Timeout)
    .with_observed_usage(observed)
    .with_attempts(attempts)
    .with_deadline_exceeded()
}

/// The deadline reached while this attempt was still being built, with nothing claimed.
///
/// The bound is the same fact as [`deadline_error`] — the caller's clock ran out, so the
/// class is `Transport` and the flag is `deadline_exceeded` — but there is no wire step to
/// name: no attempt was claimed, no byte left the process, and no connection existed to
/// drop. So the stage stays `None` and the sentence says only what happened. The stage is
/// not cosmetic here: the loop keys its dispatch bookkeeping on `stage.is_some()`, so a
/// timeout stage on a request the endpoint never saw would record a dispatch baseline for
/// it.
fn deadline_before_send(api_key: &str, deadline_ms: u64, attempts: u32) -> ProviderError {
    exit(
        api_key,
        ProviderErrorClass::Transport,
        format!(
            "the caller's own deadline of {deadline_ms} ms ran out while this request was \
             still being built; the next POST was not sent"
        ),
    )
    .with_attempts(attempts)
    .with_deadline_exceeded()
}

#[cfg(feature = "retry")]
fn deadline_during_backoff(api_key: &str, budget: &AttemptBudget) -> ProviderError {
    exit(
        api_key,
        ProviderErrorClass::Transport,
        format!(
            "the caller's own deadline of {} ms does not permit the retry backoff; \
             the previous POST was submitted, and the next POST was not sent",
            budget.deadline_ms(),
        ),
    )
    .with_attempts(budget.made())
    .with_deadline_exceeded()
}

/// Sends one request under the caller's two bounds, retrying only what a retry can help.
///
/// This is the whole of the attempt ledger's *use*: build the body, claim an attempt,
/// race the send against the cancellation token and the deadline, and decide afterwards
/// whether the class deserves another request. Every adapter does exactly this, so it is
/// written once — a second copy is where "which classes are retried" quietly becomes two
/// rules.
///
/// The order of the first two steps is the point (I2): `prepare` is construction, and
/// construction happens **before** the attempt is claimed. A body that cannot be built
/// locally is then reported with the stage the encoder refused at (`None` — nothing reached
/// the wire) and with the attempts that were really sent, instead of being counted as one
/// the endpoint refused.
///
/// Construction is also the one step the two bounds cannot be polled beside, so both are read
/// once more between it and the claim: a cancel or a deadline that came due while the body
/// was being built keeps the precedence it has in the race below, instead of losing to a
/// local refusal for a request nobody was going to send.
///
/// `send` is called once per attempt and its future is the thing the two tokens race: a
/// cancelled turn or a spent deadline drops that future, which closes the connection instead
/// of sitting on the configured request timeout.
pub async fn exchange<Prepare, Build, Send, Fut>(
    api_key: &str,
    budget: &mut AttemptBudget,
    cancel: &pet_kernel::CancelToken,
    endpoint: &str,
    mut prepare: Prepare,
    mut build: Build,
    mut send: Send,
) -> Result<reqwest::Response, ProviderError>
where
    Prepare: FnMut(bool) -> Result<AttemptBody, ProviderError>,
    Build: FnMut(reqwest::Url, &Value) -> Result<reqwest::Request, ProviderError>,
    Send: FnMut(reqwest::Request) -> Fut,
    Fut: std::future::Future<Output = Result<reqwest::Response, AttemptFailure>>,
{
    let _ = ATTEMPT_LEDGER.try_with(|ledger| ledger.enter_transport());
    let deadline = budget.deadline();
    let original = reqwest::Url::parse(endpoint).map(|mut url| {
        url.set_fragment(None);
        url
    });
    let mut current = original.clone();
    let mut visited: HashSet<_> = original.iter().cloned().collect();
    let mut replay: Option<Replay> = None;
    loop {
        if cancel.is_cancelled() {
            return Err(ProviderError::cancelled().with_attempts(budget.made()));
        }
        let prepared = (|| {
            let target = current.as_ref().map_err(|_| {
                exit(
                    api_key,
                    ProviderErrorClass::Internal,
                    "invalid model endpoint URL",
                )
            })?;
            let body = match (prepare(replay.is_some()), replay.as_ref()) {
                (Ok(body), _) => body,
                (Err(_), Some(previous)) => {
                    return Err(redirect_error(
                        api_key,
                        previous.status,
                        budget.made(),
                        "the reviewed request changed",
                    ))
                }
                (Err(error), None) => return Err(error),
            };
            let prompt = ATTEMPT_LEDGER
                .try_with(|ledger| ledger.take_prepared())
                .ok()
                .transpose()?;
            let mut request = build(target.clone(), body.json())?;
            let bytes = match &replay {
                Some(previous) => {
                    if body.must_not_be_replayed()
                        || previous.prompt != prompt
                        || request.body().and_then(reqwest::Body::as_bytes)
                            != Some(previous.bytes.as_slice())
                    {
                        return Err(redirect_error(
                            api_key,
                            previous.status,
                            budget.made(),
                            "the reviewed body or its prompt charge changed",
                        ));
                    }
                    *request.body_mut() = Some(previous.bytes.clone().into());
                    previous.bytes.clone()
                }
                None => request
                    .body()
                    .and_then(reqwest::Body::as_bytes)
                    .unwrap_or_default()
                    .to_vec(),
            };
            Ok((request, body, prompt, bytes))
        })();
        if cancel.is_cancelled() {
            return Err(ProviderError::cancelled().with_attempts(budget.made()));
        }
        if deadline.is_some_and(|at| Instant::now() >= at) {
            return Err(deadline_before_send(
                api_key,
                budget.deadline_ms(),
                budget.made(),
            ));
        }
        let (request, body, prompt, bytes) =
            prepared.map_err(|error: ProviderError| error.with_attempts(budget.made()))?;
        let mut started = false;
        let attempt = tokio::select! {
            biased;
            _ = cancel.cancelled() => AttemptStep::Cancelled,
            _ = sleep_until(deadline) => AttemptStep::Deadline,
            step = async {
                if budget.made() >= budget.allowed() {
                    return AttemptStep::Refused(exit(api_key, ProviderErrorClass::Internal, NO_ATTEMPT_ALLOWED));
                }
                if let Err(error) = pet_kernel::ports::authorize_model_dispatch() {
                    return AttemptStep::Refused(*error);
                }
                started = budget.begin();
                debug_assert!(started);
                if let Some(prompt) = prompt.clone() {
                    let _ = ATTEMPT_LEDGER.try_with(|ledger| ledger.record_send(prompt));
                }
                match send(request).await {
                    Ok(response) => AttemptStep::Response(response),
                    Err(failure) => AttemptStep::Failed(failure),
                }
            } => step,
        };
        match attempt {
            AttemptStep::Refused(error) => return Err(error.with_attempts(budget.made())),
            AttemptStep::Cancelled => {
                return Err(ProviderError::cancelled().with_attempts(budget.made()))
            }
            AttemptStep::Deadline => {
                if !started {
                    return Err(deadline_before_send(
                        api_key,
                        budget.deadline_ms(),
                        budget.made(),
                    ));
                }
                let observed = Usage::default();
                return Err(deadline_error(
                    api_key,
                    budget.deadline_ms(),
                    &observed,
                    budget.made(),
                ));
            }
            AttemptStep::Response(response) => {
                let status = response.status();
                if !status.is_redirection() {
                    return Ok(response);
                }
                record_header_failure();
                if body.must_not_be_replayed() {
                    let failure = redirect_refusal(status);
                    return Err(failed_at(
                        api_key,
                        failure.class,
                        failure.stage,
                        &Usage::default(),
                        budget.made(),
                        failure.message,
                    ));
                }
                let target = redirect_target(
                    &response,
                    original.as_ref().expect("sent URL"),
                    &mut visited,
                )
                .map_err(|reason| redirect_error(api_key, status, budget.made(), reason))?;
                if budget.made() >= budget.allowed() {
                    return Err(redirect_error(
                        api_key,
                        status,
                        budget.made(),
                        "no HTTP attempt remains",
                    ));
                }
                current = Ok(target);
                replay = Some(Replay {
                    status,
                    prompt,
                    bytes,
                });
            }
            AttemptStep::Failed(failure) => {
                debug_assert!(started);
                retry_before_output(api_key, budget, cancel, failure).await?;
                current = original.clone();
                visited = original.iter().cloned().collect();
                replay = None;
            }
        }
    }
}

/// Header failures and stream failures proven to precede output spend the same
/// retry budget. Success authorizes another trip through `exchange`, never a raw POST.
pub(crate) async fn retry_before_output(
    api_key: &str,
    budget: &mut AttemptBudget,
    cancel: &pet_kernel::CancelToken,
    failure: AttemptFailure,
) -> Result<(), ProviderError> {
    let _ = ATTEMPT_LEDGER.try_with(|ledger| ledger.record_failure(failure.stage));
    if cancel.is_cancelled() {
        return Err(ProviderError::cancelled().with_attempts(budget.made()));
    }
    #[cfg(feature = "retry")]
    match budget.after_failure(&failure) {
        AfterFailure::GiveUp => {}
        AfterFailure::Deadline => return Err(deadline_during_backoff(api_key, budget)),
        AfterFailure::Retry(wait) => {
            return tokio::select! {
                biased;
                _ = cancel.cancelled() => Err(ProviderError::cancelled().with_attempts(budget.made())),
                _ = budget.until_deadline() => Err(deadline_during_backoff(api_key, budget)),
                _ = wait_retry(wait) => Ok(()),
            };
        }
    }
    Err(failed_at(
        api_key,
        failure.class,
        failure.stage,
        &Usage::default(),
        budget.made(),
        failure.message,
    ))
}

struct Replay {
    status: reqwest::StatusCode,
    prompt: Option<SentAttempt>,
    bytes: Vec<u8>,
}

pub fn record_header_failure() {
    let _ = ATTEMPT_LEDGER.try_with(|ledger| ledger.record_failure(ProviderErrorStage::Header));
}

fn redirect_target(
    response: &reqwest::Response,
    original: &reqwest::Url,
    visited: &mut HashSet<reqwest::Url>,
) -> Result<reqwest::Url, &'static str> {
    if !matches!(response.status().as_u16(), 307 | 308) {
        return Err("only 307 and 308 may redirect a model POST");
    }
    let mut locations = response.headers().get_all(reqwest::header::LOCATION).iter();
    let Some(location) = locations.next().and_then(|value| value.to_str().ok()) else {
        return Err("missing or invalid Location");
    };
    if locations.next().is_some()
        || location.is_empty()
        || location
            .bytes()
            .any(|byte| byte.is_ascii_whitespace() || byte == b'\\')
        || location
            .as_bytes()
            .split(|byte| *byte == b'%')
            .skip(1)
            .any(|tail| tail.len() < 2 || !tail[..2].iter().all(u8::is_ascii_hexdigit))
    {
        return Err("invalid or multiple Location values");
    }
    // Url normalizes empty userinfo away. Reject the syntax as well as parsed credentials.
    let authority = location.strip_prefix("//").or_else(|| {
        location.split_once(':').and_then(|(scheme, rest)| {
            (scheme.eq_ignore_ascii_case("http") || scheme.eq_ignore_ascii_case("https"))
                .then(|| rest.trim_start_matches('/'))
        })
    });
    if authority.is_some_and(|value| {
        value
            .trim_start_matches('/')
            .split(['/', '?', '#'])
            .next()
            .is_some_and(|host| host.contains('@'))
    }) {
        return Err("Location contains userinfo");
    }
    let mut target = response
        .url()
        .join(location)
        .map_err(|_| "invalid Location")?;
    if !matches!(target.scheme(), "http" | "https")
        || target.origin() != original.origin()
        || !target.username().is_empty()
        || target.password().is_some()
    {
        return Err("Location is outside the configured origin or contains userinfo");
    }
    target.set_fragment(None);
    if !visited.insert(target.clone()) {
        return Err("redirect loop");
    }
    Ok(target)
}

fn redirect_error(
    api_key: &str,
    status: reqwest::StatusCode,
    attempts: u32,
    reason: &str,
) -> ProviderError {
    failed_at(api_key, ProviderErrorClass::RequestRejected, ProviderErrorStage::Header,
        &Usage::default(), attempts, staged_failure(ProviderErrorStage::Header,
            format_args!("the endpoint answered {status}; redirect refused: {reason}; the next POST was not sent")))
}

/// `"{stage} stage: {detail}"` — the stage first, so a failure cannot be re-filed as
/// something it never said.
pub fn staged_failure(stage: ProviderErrorStage, detail: impl std::fmt::Display) -> String {
    format!("{} stage: {detail}", stage.label())
}

/// Appends the usage this attempt had already observed, when it had any.
///
/// A failed attempt that reported usage is not a request of unknown cost: the number
/// arrived, and dropping it because the stream ended badly is how a measured request was
/// booked as "no body" (H0-A20).
pub fn with_observed_usage(message: String, usage: &Usage) -> String {
    if !usage.is_measured() {
        return message;
    }
    format!(
        "{message} (usage already observed on this attempt before it failed: \
         input_tokens={}, output_tokens={})",
        usage.input_tokens, usage.output_tokens
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(feature = "retry")]
    #[tokio::test(start_paused = true)]
    async fn unscoped_retry_uses_the_tokio_clock() {
        let delay = Duration::from_secs(30);
        let start = Instant::now();
        wait_retry(delay).await;
        assert_eq!(start.elapsed(), delay);
    }
    use pet_kernel::ports::ProviderErrorClass;

    fn build_test_post(target: reqwest::Url, _: &Value) -> Result<reqwest::Request, ProviderError> {
        Ok(reqwest::Request::new(reqwest::Method::POST, target))
    }

    fn failure(class: ProviderErrorClass) -> AttemptFailure {
        AttemptFailure {
            class,
            retry_after: None,
            message: "test".to_string(),
            stage: ProviderErrorStage::Header,
        }
    }

    #[cfg(feature = "retry")]
    #[tokio::test]
    async fn a_retry_cancelled_during_prepare_cannot_replace_the_sent_attempt() {
        let cancel = pet_kernel::CancelToken::new();
        let ledger = pet_kernel::ports::AttemptLedger::new(100, 200);
        let mut prepares = 0;
        let mut budget = AttemptBudget::plan(2, None).unwrap();
        let result = pet_kernel::ports::ATTEMPT_LEDGER
            .scope(
                ledger.clone(),
                exchange(
                    "",
                    &mut budget,
                    &cancel,
                    "http://localhost/",
                    |_| {
                        prepares += 1;
                        let delta = if prepares == 1 { 20 } else { -10 };
                        pet_kernel::ports::AttemptLedger::stage_delta(delta);
                        let body = Bodies::new(None)
                            .prepare(&mut request(), None, |_| Ok(Value::Null), false)
                            .unwrap();
                        if prepares == 2 {
                            cancel.cancel("test stop", "test");
                        }
                        Ok(body)
                    },
                    build_test_post,
                    |_| async { Err(failure(ProviderErrorClass::ServerError)) },
                ),
            )
            .await
            .unwrap_err();
        assert_eq!(result.class, ProviderErrorClass::Cancelled);
        assert_eq!(result.attempts, 1);
        assert_eq!(prepares, 2);
        let sent = ledger.sent();
        assert_eq!(
            sent.iter()
                .map(|frame| frame.prompt_tokens)
                .collect::<Vec<_>>(),
            [120],
            "the refused retry must not replace the frame that was sent"
        );
        assert_eq!(sent[0].delta, 20);
        assert_eq!(sent[0].failure_stage, Some(ProviderErrorStage::Header));
    }

    #[test]
    fn a_request_with_no_attempt_allowed_is_planned_as_nothing() {
        assert!(AttemptBudget::plan(0, None).is_none());
    }

    #[test]
    fn the_adapter_s_own_retry_cap_bounds_the_caller_s_budget() {
        let budget = AttemptBudget::plan(u32::MAX, None).expect("planned");
        let policy = RetryPolicy::default();
        assert_eq!(budget.allowed(), policy.max_retries + 1);
    }

    #[test]
    fn a_smaller_caller_budget_wins() {
        let budget = AttemptBudget::plan(2, None).expect("planned");
        assert_eq!(budget.allowed(), 2);
    }

    #[test]
    fn the_budget_cannot_be_overrun_by_calling_begin_too_often() {
        let mut budget = AttemptBudget::plan(2, None).expect("planned");
        assert!(budget.begin());
        assert!(budget.begin());
        assert!(!budget.begin());
        assert_eq!(budget.made(), 2);
    }

    #[test]
    fn a_verdict_class_is_not_retried() {
        let mut budget = AttemptBudget::plan(4, None).expect("planned");
        budget.begin();
        assert!(matches!(
            budget.after_failure(&failure(ProviderErrorClass::RequestRejected)),
            AfterFailure::GiveUp
        ));
    }

    #[test]
    fn a_transient_class_is_retried_while_the_budget_lasts() {
        let mut budget = AttemptBudget::plan(2, None).expect("planned");
        budget.begin();
        assert!(matches!(
            budget.after_failure(&failure(ProviderErrorClass::ServerError)),
            AfterFailure::Retry(_)
        ));
    }

    #[test]
    fn a_retry_the_budget_cannot_pay_for_is_given_up() {
        let mut budget = AttemptBudget::plan(1, None).expect("planned");
        budget.begin();
        assert!(matches!(
            budget.after_failure(&failure(ProviderErrorClass::ServerError)),
            AfterFailure::GiveUp
        ));
    }

    #[test]
    fn a_wait_that_outlives_the_deadline_is_the_deadline() {
        let mut budget = AttemptBudget::plan(4, Some(1)).expect("planned");
        budget.begin();
        assert!(matches!(
            budget.after_failure(&failure(ProviderErrorClass::RateLimited)),
            AfterFailure::Deadline
        ));
    }

    #[test]
    fn a_zero_deadline_is_no_deadline_at_all() {
        assert!(AttemptBudget::plan(4, Some(0))
            .expect("planned")
            .deadline()
            .is_none());
    }

    #[test]
    fn the_shared_exits_redact_the_text_they_are_handed() {
        // These three exits live outside the adapters, so the adapter's own "one redacting
        // exit" guard cannot see them. The key must not survive any of them.
        let key = "sk-live-very-secret";
        let observed = Usage::default();

        let gave_up = failed_at(
            key,
            ProviderErrorClass::ServerError,
            ProviderErrorStage::Header,
            &observed,
            2,
            format!("the endpoint echoed {key} back"),
        );
        assert!(!gave_up.message.contains(key), "{}", gave_up.message);
        assert_eq!(gave_up.attempts, 2);

        let deadline = deadline_error(key, 250, &observed, 3);
        assert!(!deadline.message.contains(key));
        assert!(deadline.deadline_exceeded);
        assert_eq!(deadline.attempts, 3);
        // The sentence itself is fixed; only the number comes from the call.
        assert!(deadline.message.contains("250 ms"));
    }

    // -----------------------------------------------------------------------
    // What one call re-encodes, and where construction stops being an attempt (I2)
    // -----------------------------------------------------------------------

    fn request() -> ProviderRequest {
        ProviderRequest {
            request_id: "request:bodies".to_string(),
            provider_id: "test:bodies".to_string(),
            model_id: "test-model".to_string(),
            messages: vec![pet_kernel::ports::ChatMessage::new(
                pet_kernel::ports::Role::User,
                "hi",
            )],
            tools: vec![],
            max_tokens: 64,
            reasoning_enabled: false,
            attempts_remaining: u32::MAX,
            deadline_ms: None,
        }
    }

    /// Encodes the request's user text and counts how often it was asked to.
    fn counting_encode(
        seen: &std::cell::Cell<u32>,
    ) -> impl Fn(&ProviderRequest) -> Result<Value, String> + '_ {
        move |request: &ProviderRequest| {
            seen.set(seen.get() + 1);
            Ok(serde_json::json!({ "text": request.messages[0].text }))
        }
    }

    #[test]
    fn a_call_with_no_refresh_hook_encodes_its_body_once() {
        let mut request = request();
        let mut bodies = Bodies::new(None);
        let seen = std::cell::Cell::new(0);
        for _ in 0..3 {
            let attempt = bodies
                .prepare(&mut request, None, counting_encode(&seen), false)
                .expect("encoded");
            assert!(!attempt.must_not_be_replayed());
        }
        assert_eq!(seen.get(), 1);
    }

    #[test]
    fn a_body_seeded_by_the_caller_is_never_re_encoded() {
        let mut request = request();
        let mut bodies = Bodies::new(Some(serde_json::json!({ "text": "seeded" })));
        let seen = std::cell::Cell::new(0);
        let attempt = bodies
            .prepare(&mut request, None, counting_encode(&seen), false)
            .expect("encoded");
        assert_eq!(attempt.json()["text"], "seeded");
        assert_eq!(seen.get(), 0);
    }

    #[test]
    fn a_non_live_hook_reuses_encoding_when_the_reviewed_request_matches() {
        let mut request = request();
        let mut bodies = Bodies::new(None);
        let seen = std::cell::Cell::new(0);
        let hook = |request: &mut ProviderRequest| {
            request.messages[0].text = "hi!".into();
            false
        };
        let first = bodies
            .prepare(&mut request, Some(hook), counting_encode(&seen), false)
            .expect("encoded");
        let second = bodies
            .prepare(&mut request, Some(hook), counting_encode(&seen), false)
            .expect("encoded");
        // The second review leaves the request unchanged.
        assert_eq!(first.json()["text"], "hi!");
        assert_eq!(second.json()["text"], "hi!");
        assert!(!second.must_not_be_replayed());
        assert_eq!(seen.get(), 1);
    }

    #[test]
    fn a_live_block_is_re_read_and_re_encoded_on_every_attempt() {
        let mut request = request();
        let mut bodies = Bodies::new(None);
        let seen = std::cell::Cell::new(0);
        let hook = |request: &mut ProviderRequest| {
            request.messages[0].text.push('!');
            true
        };
        let first = bodies
            .prepare(&mut request, Some(hook), counting_encode(&seen), false)
            .expect("encoded");
        assert_eq!(first.json()["text"], "hi!");
        assert!(first.must_not_be_replayed());
        let second = bodies
            .prepare(&mut request, Some(hook), counting_encode(&seen), false)
            .expect("encoded");
        assert_eq!(second.json()["text"], "hi!!");
        assert!(second.must_not_be_replayed());
        assert_eq!(seen.get(), 2);
    }

    #[test]
    fn the_attempt_that_stops_being_live_is_encoded_again_without_it() {
        thread_local! {
            static LIVE: std::cell::Cell<bool> = const { std::cell::Cell::new(true) };
        }
        let mut request = request();
        let mut bodies = Bodies::new(None);
        let seen = std::cell::Cell::new(0);
        let hook = |request: &mut ProviderRequest| {
            if LIVE.with(|live| live.get()) {
                request.messages[0].text = "with the block".to_string();
                true
            } else {
                request.messages[0].text = "without the block".to_string();
                false
            }
        };
        let first = bodies
            .prepare(&mut request, Some(hook), counting_encode(&seen), false)
            .expect("encoded");
        assert_eq!(first.json()["text"], "with the block");
        assert!(first.must_not_be_replayed());
        LIVE.with(|live| live.set(false));
        // The last body carried a block the authority no longer offers: keeping it would
        // send material the call has just been told is not live.
        let second = bodies
            .prepare(&mut request, Some(hook), counting_encode(&seen), false)
            .expect("encoded");
        assert_eq!(second.json()["text"], "without the block");
        assert!(!second.must_not_be_replayed());
        assert_eq!(seen.get(), 2);
    }

    #[tokio::test]
    async fn a_body_that_cannot_be_built_spends_no_attempt_and_sends_nothing() {
        let cancel = pet_kernel::CancelToken::new();
        let mut budget = AttemptBudget::plan(2, None).expect("planned");
        let sends = std::cell::Cell::new(0);
        let error = exchange(
            "sk-test",
            &mut budget,
            &cancel,
            "http://localhost/",
            |_| {
                Err(ProviderError::new(
                    ProviderErrorClass::Internal,
                    "this conversation cannot be encoded",
                ))
            },
            build_test_post,
            |_| {
                sends.set(sends.get() + 1);
                async { Err(failure(ProviderErrorClass::ServerError)) }
            },
        )
        .await
        .expect_err("a local refusal is the answer");
        assert_eq!(sends.get(), 0);
        assert_eq!(error.attempts, 0);
        // The stage the encoder refused at, not one an attempt would have produced.
        assert!(error.stage.is_none());
        assert_eq!(budget.made(), 0);
    }

    // -----------------------------------------------------------------------
    // The precedence construction must not move: a bound outranks a local refusal
    // -----------------------------------------------------------------------

    #[tokio::test]
    async fn a_cancel_raised_while_the_body_is_built_wins_over_the_local_refusal() {
        // Construction is synchronous, so it is the one window neither bound can be polled
        // in. A turn stopped inside that window is still a cancellation: the caller's
        // bound is the answer, not the encoder's sentence about a request nobody will send.
        let cancel = pet_kernel::CancelToken::new();
        let mut budget = AttemptBudget::plan(2, None).expect("planned");
        let sends = std::cell::Cell::new(0);
        let error = exchange(
            "sk-test",
            &mut budget,
            &cancel,
            "http://localhost/",
            |_| {
                cancel.cancel("user_cancelled", "test");
                Err(ProviderError::new(
                    ProviderErrorClass::Internal,
                    "this conversation cannot be encoded",
                ))
            },
            build_test_post,
            |_| {
                sends.set(sends.get() + 1);
                async { Err(failure(ProviderErrorClass::ServerError)) }
            },
        )
        .await
        .expect_err("the cancel is the answer");
        assert_eq!(error.class, ProviderErrorClass::Cancelled);
        assert_eq!(sends.get(), 0, "nothing was sent");
        assert_eq!(budget.made(), 0, "no attempt was claimed");
    }

    #[tokio::test]
    async fn a_deadline_spent_during_construction_wins_over_the_local_refusal() {
        // The clock runs out *inside* construction: a 5 ms build against a 1 ms bound. A
        // blocking sleep cannot return early, so the deadline is certainly behind us when the
        // body is handed back; what this pins is the precedence, not the clock's resolution.
        let cancel = pet_kernel::CancelToken::new();
        let mut budget = AttemptBudget::plan(2, Some(1)).expect("planned");
        let sends = std::cell::Cell::new(0);
        let error = exchange(
            "sk-test",
            &mut budget,
            &cancel,
            "http://localhost/",
            |_| {
                std::thread::sleep(Duration::from_millis(5));
                Err(ProviderError::new(
                    ProviderErrorClass::Internal,
                    "this conversation cannot be encoded",
                ))
            },
            build_test_post,
            |_| {
                sends.set(sends.get() + 1);
                async { Err(failure(ProviderErrorClass::ServerError)) }
            },
        )
        .await
        .expect_err("the deadline is the answer");
        // The same class and flag as any other deadline: the caller's bound ran out.
        assert_eq!(error.class, ProviderErrorClass::Transport);
        assert!(error.deadline_exceeded, "{}", error.message);
        // But no attempt was claimed, so there is no wire step to name and nothing was
        // abandoned. A stage here would make the loop book a dispatch for a request the
        // endpoint never saw.
        assert_eq!(error.attempts, 0, "no attempt went on the wire");
        assert!(
            error.stage.is_none(),
            "nothing reached the wire, so no stage may be named: {}",
            error.message
        );
        assert!(!error.message.contains("connection"), "{}", error.message);
        assert!(!error.message.contains("dropped"), "{}", error.message);
        assert_eq!(sends.get(), 0, "nothing was sent");
        assert_eq!(budget.made(), 0, "no attempt was claimed");
    }

    #[tokio::test]
    async fn a_cancel_still_outranks_a_spent_deadline_after_construction() {
        // The raced order is cancel first, then deadline. Checking the two bounds after a
        // synchronous build does not turn that into two rules — including when both come due
        // during that build.
        let cancel = pet_kernel::CancelToken::new();
        let mut budget = AttemptBudget::plan(2, Some(1)).expect("planned");
        let error = exchange(
            "sk-test",
            &mut budget,
            &cancel,
            "http://localhost/",
            |_| {
                std::thread::sleep(Duration::from_millis(5));
                cancel.cancel("user_cancelled", "test");
                Err(ProviderError::new(
                    ProviderErrorClass::Internal,
                    "this conversation cannot be encoded",
                ))
            },
            build_test_post,
            |_| async { Err(failure(ProviderErrorClass::ServerError)) },
        )
        .await
        .expect_err("the cancel is the answer");
        assert_eq!(error.class, ProviderErrorClass::Cancelled);
        assert_eq!(budget.made(), 0);
    }
}
