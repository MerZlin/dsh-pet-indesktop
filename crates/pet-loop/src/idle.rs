//! The stream-idle watchdog: how long a provider stream may say nothing, and what
//! the turn does about it.
//!
//! Why this exists: until now a stream had exactly two bounds, and both are about
//! *how much*, not *whether anything is happening at all* — the byte ceilings
//! (`crates/pet-providers/src/sse.rs`) and the caller's deadline (H0-A11). A
//! connection that opens cleanly and then neither speaks nor closes sits inside
//! both: no bytes arrive to bound, and the only clock that ends the wait is the
//! whole-request deadline, which is minutes long by default. To the person
//! watching, the turn is indistinguishable from thinking — the silent half of
//! "never look dead" was missing. This module is that half.
//!
//! The design has three pieces, and the split is the point:
//!
//! * **The observation is one monotonic clock** ([`StreamActivity`]). It is fed
//!   by two kinds of signals: the
//!   framing layer's valid-chunk report ([`ProviderSink::on_wire_event`],
//!   defined in `pet-providers/src/sse.rs` — heartbeats and comments do not
//!   count) and output or usage the sink receives. Only output changes phase. There is
//!   one answer to "how long since the stream last said something".
//!
//! * **The thresholds are per phase, never one number** ([`StreamIdlePolicy`]).
//!   "Silent" means three different things depending on what the stream has
//!   done so far, and each has its own allowance and its own remedy — see
//!   [`IdlePhase`].
//!
//! * **The action is taken by the turn, not the adapter** ([`drive_stream`]).
//!   Only the loop knows whether anything was dispatched, whether a retry would
//!   replay side effects, and what the terminal has to say. The watchdog runs
//!   inside the same task as the stream — one `select!`, no spawned helper —
//!   so a fired watchdog leaves no timer and no task behind when the turn ends.
//!
//! [`ProviderSink::on_wire_event`]: pet_kernel::ports::ProviderSink::on_wire_event

use std::future::Future;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use tokio::time::Instant;

use pet_kernel::ports::{ProviderError, ProviderErrorClass, ProviderErrorStage, ProviderOutcome};
use pet_kernel::{CancelToken, Identity};

use crate::DisplaySink;

/// The default first-response allowance, in milliseconds.
///
/// Five minutes, matching the DeepSeek adapter's 300 s stream-idle default in
/// `dsh-src` (`_research/dsh-src`). Any valid chunk, usage frame or observable
/// reasoning delta resets the silence clock, so a healthy stream keeps itself alive
/// across arbitrarily long responses. The allowance exists to end a connection that
/// has genuinely stopped saying anything.
const DEFAULT_FIRST_RESPONSE_MS: u64 = 300_000;

/// The default mid-stream allowance, in milliseconds.
///
/// Five minutes for the same reason: a stream that already delivered output gets the
/// same 300 s no-activity allowance per phase, reset by every valid chunk. Provider
/// buffering, slow token generation and proxy behavior create legitimate gaps, and the
/// watchdog must not classify a live stream as dead before the endpoint itself has been
/// silent for that long.
const DEFAULT_MID_STREAM_MS: u64 = 300_000;

/// The default bounded wait granted to a mid-stream silence, in milliseconds.
///
/// Thirty seconds, granted once per silence episode after the mid-stream allowance is
/// spent. A mid-stream cutoff abandons output the person has already read, so it gets
/// one grace window to absorb a proxy hiccup; a chunk during the grace re-arms the
/// episode, and the grace is bounded so a truly silent stream still ends.
const DEFAULT_MID_STREAM_GRACE_MS: u64 = 30_000;

/// The default long-thinking allowance, in milliseconds.
///
/// Five minutes, the same 300 s initial allowance as every other phase. A reasoning
/// request that streams nothing yet is indistinguishable from a silent endpoint; once
/// any valid chunk or observable reasoning arrives the clock resets.
const DEFAULT_THINKING_MS: u64 = 300_000;

/// The bounds of the watchdog's own tick: often enough that a fired threshold is
/// noticed promptly, rare enough that a healthy two-minute stream is not woken
/// thousands of times. The tick itself is derived from the smallest enabled
/// threshold (an eighth of it), clamped into this range.
const TICK_FLOOR: Duration = Duration::from_millis(5);
const TICK_CEILING: Duration = Duration::from_millis(250);

/// Bound cooperative cancellation even when the caller has no deadline.
const CANCEL_ACK_WINDOW: Duration = Duration::from_millis(250);

/// The three silences a stream can fall into.
///
/// They are distinguished because they are different facts with different
/// remedies, and filing them under one timeout would get all three wrong:
///
/// * [`IdlePhase::BeforeFirstChunk`] — the request left and nothing, not one
///   byte of content came back. Metadata may have arrived. A bounded re-ask
///   can be safe if no work started in the turn.
/// * [`IdlePhase::MidStream`] — content already arrived, and then the stream
///   stopped. The person has read the first half. A blind retry would either
///   repeat that half or contradict it, so this silence is never retried: it
///   gets one bounded wait, then the turn is ended honestly, with what already
///   streamed left where the user can see it.
/// * [`IdlePhase::LongThinking`] — no output has arrived yet, but the request
///   asked the model to reason, and a reasoning phase can be legitimately
///   silent (some endpoints stream thinking; some buffer it). This silence gets
///   the wide allowance, because killing a slow thinker is the false positive
///   the whole design is argued against. Past that allowance it is treated
///   like [`IdlePhase::BeforeFirstChunk`]: nothing was produced, so a bounded
///   re-ask can be safe if no work started in the turn.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum IdlePhase {
    BeforeFirstChunk,
    MidStream,
    LongThinking,
}

impl IdlePhase {
    /// The wire stage the cutoff is booked under (H0-A20): before the first
    /// chunk nothing says the response's status line ever mattered, so the
    /// failure is a header-stage one; after content arrived it is the stream
    /// that broke.
    fn stage(self) -> ProviderErrorStage {
        match self {
            IdlePhase::BeforeFirstChunk | IdlePhase::LongThinking => ProviderErrorStage::Header,
            IdlePhase::MidStream => ProviderErrorStage::Stream,
        }
    }
}

/// Which silence a quiet stream is in, from the two facts that decide it.
///
/// Split out of the drive loop so the classification is testable without a
/// stream: only *observed* facts — has content arrived, did the request
/// ask for reasoning — never a guess from timings.
fn phase_for(saw_content: bool, reasoning_enabled: bool) -> IdlePhase {
    if saw_content {
        IdlePhase::MidStream
    } else if reasoning_enabled {
        IdlePhase::LongThinking
    } else {
        IdlePhase::BeforeFirstChunk
    }
}

/// The per-phase allowances of the idle watchdog.
///
/// Zero disables the phase's watch: a caller that wants the pre-watchdog
/// behaviour for one phase sets its allowance to 0, and a policy of all zeros
/// is exactly the old loop — one deadline race and nothing else. That is a
/// per-phase override. The watchdog is enabled by default (`LoopConfig::
/// stream_idle_enabled` defaults to `true`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StreamIdlePolicy {
    /// [`IdlePhase::BeforeFirstChunk`]: nothing at all arrived after the
    /// request was sent. See [`DEFAULT_FIRST_RESPONSE_MS`].
    pub first_response_ms: u64,
    /// [`IdlePhase::MidStream`]: content had started and then stopped. See
    /// [`DEFAULT_MID_STREAM_MS`].
    pub mid_stream_ms: u64,
    /// The one bounded wait a mid-stream silence gets after its allowance is
    /// spent, before the cutoff is declared. See [`DEFAULT_MID_STREAM_GRACE_MS`].
    pub mid_stream_grace_ms: u64,
    /// [`IdlePhase::LongThinking`]: a reasoning request that has not produced
    /// anything yet. See [`DEFAULT_THINKING_MS`].
    pub thinking_ms: u64,
}

impl Default for StreamIdlePolicy {
    fn default() -> StreamIdlePolicy {
        StreamIdlePolicy {
            first_response_ms: DEFAULT_FIRST_RESPONSE_MS,
            mid_stream_ms: DEFAULT_MID_STREAM_MS,
            mid_stream_grace_ms: DEFAULT_MID_STREAM_GRACE_MS,
            thinking_ms: DEFAULT_THINKING_MS,
        }
    }
}

impl StreamIdlePolicy {
    /// The allowance one phase gets. Zero means the phase is not watched.
    fn threshold(&self, phase: IdlePhase) -> Duration {
        let ms = match phase {
            IdlePhase::BeforeFirstChunk => self.first_response_ms,
            IdlePhase::MidStream => self.mid_stream_ms,
            IdlePhase::LongThinking => self.thinking_ms,
        };
        Duration::from_millis(ms)
    }

    /// The bounded wait after a mid-stream allowance is spent.
    fn grace(&self) -> Duration {
        Duration::from_millis(self.mid_stream_grace_ms)
    }

    /// How often the watchdog wakes to measure the silence.
    ///
    /// Derived from the smallest enabled allowance rather than fixed: a test
    /// policy with 100 ms allowances needs a tick far finer than a production
    /// policy with 30 s ones, and one fixed number cannot be both. `None` when
    /// every phase is disabled — the watchdog then adds no timer at all.
    pub(crate) fn tick(&self) -> Option<Duration> {
        let smallest = [self.first_response_ms, self.mid_stream_ms, self.thinking_ms]
            .into_iter()
            .filter(|ms| *ms > 0)
            .min()?;
        Some((Duration::from_millis(smallest) / 8).clamp(TICK_FLOOR, TICK_CEILING))
    }
}

/// The monotonic record of when a stream last said something that counts.
///
/// "Counts" is the framing layer's definition, not this type's — see
/// `pet_providers::sse::Frame::is_valid_chunk`: complete event payloads and
/// forwarded deltas, never heartbeats or comments. This type only guarantees
/// the *clock*: `tokio::time::Instant` is monotonic, so a wall-clock
/// adjustment (NTP step, manual change) cannot make a live stream look silent
/// or a silent one look alive — which is exactly the failure a wall clock
/// would introduce here.
///
/// Shared behind an `Arc` because it is written from inside the stream (the
/// sink the provider calls) and read from outside it (the watchdog racing that
/// same stream). A `Mutex`, not atomics: two writers may stamp in one delta
/// burst and a lost update is a *younger* clock than the truth, which is how a
/// live stream gets killed.
#[derive(Clone, Debug)]
pub(crate) struct StreamActivity {
    inner: Arc<Mutex<StreamActivityInner>>,
}

#[derive(Debug)]
struct StreamActivityInner {
    /// When the watch started — the moment the request was handed to the wire.
    started: Instant,
    /// The last valid chunk, or `None` when nothing valid has arrived yet.
    last_valid_chunk: Option<Instant>,
    /// Metadata proves wire activity without proving that output has started.
    saw_content: bool,
}

impl StreamActivity {
    /// Starts the clock. Called where the request is built: the wait for the
    /// first chunk is measured from here, not from the first tick.
    pub(crate) fn new() -> StreamActivity {
        StreamActivity {
            inner: Arc::new(Mutex::new(StreamActivityInner {
                started: Instant::now(),
                last_valid_chunk: None,
                saw_content: false,
            })),
        }
    }

    /// Restarts the silence clock for any valid chunk. Only output changes
    /// the phase, since a role or usage event can precede buffered thinking.
    pub(crate) fn note_valid_chunk(&self, has_content: bool) {
        let mut inner = self.inner.lock().expect("stream activity lock");
        inner.last_valid_chunk = Some(Instant::now());
        inner.saw_content |= has_content;
    }

    /// Reads the silence clock and phase together so both describe the same chunk.
    fn snapshot(&self) -> (Duration, bool) {
        let inner = self.inner.lock().expect("stream activity lock");
        let idle = inner.last_valid_chunk.unwrap_or(inner.started).elapsed();
        (idle, inner.saw_content)
    }
}

/// What the watchdog decided when it ended a stream.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct IdleFact {
    /// Which silence the stream was in — the classification the remedy follows.
    pub(crate) phase: IdlePhase,
    /// How long the stream had actually been silent when it was cut off.
    pub(crate) idle: Duration,
    /// The allowance that was crossed.
    pub(crate) threshold: Duration,
    /// The bounded wait that elapsed after the allowance. Zero except for a
    /// mid-stream cutoff, which is the only phase that gets one.
    pub(crate) waited_grace: Duration,
    pub(crate) stopped_attempts: Option<u32>,
}

impl IdleFact {
    /// One sentence naming the silence and its numbers, for the progress
    /// diagnostic and the first-failure ledger.
    pub(crate) fn summary(&self) -> String {
        let idle_ms = self.idle.as_millis();
        let threshold_ms = self.threshold.as_millis();
        match self.phase {
            IdlePhase::BeforeFirstChunk => format!(
                "the provider stream produced nothing usable and was silent for {idle_ms} ms \
                 (first-response allowance {threshold_ms} ms); the connection was dropped"
            ),
            IdlePhase::LongThinking => format!(
                "the provider stream produced nothing usable and was silent for {idle_ms} ms, \
                 past the {threshold_ms} ms thinking allowance; the connection was dropped"
            ),
            IdlePhase::MidStream => format!(
                "the provider stream went silent for {idle_ms} ms after partial output had \
                 already streamed (allowance {threshold_ms} ms plus a {} ms bounded wait); the \
                 connection was dropped",
                self.waited_grace.as_millis(),
            ),
        }
    }

    /// The detail a `stream_idle_timeout` terminal carries: the summary, what
    /// was preserved, and why no retry followed (or that the retry allowance was spent).
    pub(crate) fn terminal_detail(&self, retry_note: &str) -> String {
        let preserved = match self.phase {
            IdlePhase::MidStream => {
                " The part that already streamed stays with the user — nothing is rolled \
                 back — and no tool call from the cut-off stream was run: a stream that was \
                 cut off cannot prove its call set was complete."
            }
            IdlePhase::BeforeFirstChunk | IdlePhase::LongThinking => {
                " No output from that request was used."
            }
        };
        format!("{}.{preserved} {retry_note}", self.summary())
    }

    /// The error the cutoff is booked under in the turn's usage ledger.
    ///
    /// Class `Transport`, because the endpoint stopped answering without
    /// pronouncing on the request — the same class a reset or a dead body
    /// carries, which is what a silent stream *is*. The stage follows the
    /// phase (H0-A20), so the ledger's missing-usage reason stays honest:
    /// `http_error_no_body` before the first chunk, `provider_did_not_report`
    /// after it. What separates this from every other transport failure is not
    /// the error but the turn's reason code — the terminal says
    /// `stream_idle_timeout`, and this message says it in prose.
    pub(crate) fn provider_error(&self) -> ProviderError {
        let stage = self.phase.stage();
        ProviderError::new(
            ProviderErrorClass::Transport,
            format!("{} stage: {}", stage.label(), self.summary(),),
        )
        .with_stage(stage)
        .with_attempts(self.stopped_attempts.unwrap_or_default())
    }
}

/// What one raced stream returned, in the vocabulary the booking code already
/// speaks.
#[derive(Debug)]
pub(crate) enum StreamDrive {
    /// The provider future resolved — the answer or its error, unchanged. A
    /// provider-reported cancellation carries the adapter's stage and attempt count.
    Completed(Result<ProviderOutcome, ProviderError>),
    /// Stop was observed, but the provider did not resolve within the bounded wait.
    CancelUnconfirmed,
    /// The caller's own deadline fired first: the fact H0-A11/H0-A12 already
    /// names, reached here instead of through `tokio::time::timeout` so it can
    /// race beside the watchdog.
    Deadline,
    /// The watchdog ended the stream: which silence, and with what numbers.
    IdleTimeout(IdleFact),
}

/// Everything the watchdog needs that the stream future does not own.
///
/// The caller resolves these inputs once per request so the drive cannot
/// accidentally select a different policy or deadline.
pub(crate) struct StreamWatch {
    /// The caller's own deadline (H0-A12), already resolved to a duration.
    pub(crate) deadline: Option<Duration>,
    pub(crate) cancel: CancelToken,
    pub(crate) request_cancel: CancelToken,
    pub(crate) activity: StreamActivity,
    pub(crate) policy: Option<StreamIdlePolicy>,
    /// Whether the request asked the model to reason — the fact that separates
    /// a silent thinker from a dead connection before the first chunk.
    pub(crate) reasoning_enabled: bool,
    pub(crate) display: Arc<dyn DisplaySink>,
    pub(crate) identity: Identity,
}

/// Races one provider stream against the caller's deadline and the idle
/// watchdog — in this task, with no helper spawned.
///
/// With the watchdog enabled, Stop suspends idle decisions and gives the same
/// provider future a short acknowledgement window, capped by the original
/// deadline. A ready provider result always wins: only it can report its HTTP
/// attempts (H0-A10). If the provider stays pending, the token is enough to
/// settle the logical turn. Dropping the future cannot attest physical
/// quiescence or recover its attempt count. With the watchdog disabled, the
/// original provider/deadline race still owns cancellation.
///
/// The cutoff's final token check is its decision point: a Stop observed after
/// that point can select the logical terminal, but cannot recover the dropped
/// provider result.
///
/// The grace window is per silence *episode*: a stream that crosses its
/// mid-stream allowance, then produces a chunk during the wait, is re-armed —
/// the next silence gets the full allowance again. Only an uninterrupted
/// silence burns the whole grace.
pub(crate) async fn drive_stream<F>(streamed: F, watch: &StreamWatch) -> StreamDrive
where
    F: Future<Output = Result<ProviderOutcome, ProviderError>>,
{
    tokio::pin!(streamed);
    let deadline_at = watch.deadline.map(|duration| Instant::now() + duration);
    let deadline = async {
        match deadline_at {
            Some(at) => tokio::time::sleep_until(at).await,
            None => std::future::pending().await,
        }
    };
    tokio::pin!(deadline);
    let Some((policy, tick)) = watch
        .policy
        .and_then(|policy| Some((policy, policy.tick()?)))
    else {
        return tokio::select! {
            biased;
            result = &mut streamed => StreamDrive::Completed(result),
            _ = &mut deadline => StreamDrive::Deadline,
        };
    };
    if watch.cancel.is_cancelled() {
        return StreamDrive::Completed(Err(ProviderError::cancelled().with_attempts(0)));
    }
    let mut grace_started: Option<Instant> = None;
    loop {
        tokio::select! {
            biased;
            result = &mut streamed => return StreamDrive::Completed(result),
            _ = watch.cancel.cancelled() => break,
            _ = &mut deadline => return StreamDrive::Deadline,
            _ = tokio::time::sleep(tick) => {}
        }
        // Stop can arrive on another thread after the select polled the token.
        if watch.cancel.is_cancelled() {
            break;
        }
        let (idle, saw_content) = watch.activity.snapshot();
        let phase = phase_for(saw_content, watch.reasoning_enabled);
        let threshold = policy.threshold(phase);
        if threshold.is_zero() || idle < threshold {
            // Healthy — and a fresh chunk during a grace window re-arms it.
            grace_started = None;
            continue;
        }
        let waited_grace = match phase {
            IdlePhase::BeforeFirstChunk | IdlePhase::LongThinking => Duration::ZERO,
            IdlePhase::MidStream => match grace_started {
                None => {
                    grace_started = Some(Instant::now());
                    watch.display.diagnostic(
                        &watch.identity,
                        "progress",
                        &format!(
                            "the provider stream has been silent for {} ms; giving it up to \
                             {} ms more before the turn stops waiting",
                            idle.as_millis(),
                            policy.grace().as_millis(),
                        ),
                    );
                    continue;
                }
                Some(started) if started.elapsed() >= policy.grace() => started.elapsed(),
                Some(_) => continue,
            },
        };
        if watch.cancel.is_cancelled() {
            break;
        }
        watch.request_cancel.cancel(
            "stream_idle_timeout",
            &pet_kernel::time::now_rfc3339_millis(),
        );
        let stopped_attempts = tokio::select! {
            biased;
            result = &mut streamed => Some(match result {
                Ok(outcome) => outcome.attempts,
                Err(error) => error.attempts,
            }),
            _ = &mut deadline => None,
            _ = tokio::time::sleep(CANCEL_ACK_WINDOW) => None,
        };
        return StreamDrive::IdleTimeout(IdleFact {
            phase,
            idle,
            threshold,
            waited_grace,
            stopped_attempts,
        });
    }
    let reason = watch.cancel.reason();
    let at = watch.cancel.cancelled_at();
    watch.request_cancel.cancel(
        reason.as_deref().unwrap_or("user_stop"),
        at.as_deref().unwrap_or_default(),
    );
    tokio::select! {
        biased;
        result = &mut streamed => StreamDrive::Completed(result),
        _ = &mut deadline => StreamDrive::CancelUnconfirmed,
        _ = tokio::time::sleep(CANCEL_ACK_WINDOW) => StreamDrive::CancelUnconfirmed,
    }
}

#[cfg(test)]
pub(super) mod tests {
    use super::*;
    use crate::NullDisplay;
    use pet_kernel::ports::{FinishReason, Usage};

    /// A policy whose allowances are short enough to exercise under a paused
    /// clock: 100 ms everywhere, 60 ms of grace.
    pub(crate) fn test_policy() -> StreamIdlePolicy {
        StreamIdlePolicy {
            first_response_ms: 100,
            mid_stream_ms: 100,
            mid_stream_grace_ms: 60,
            thinking_ms: 1_000,
        }
    }

    pub(crate) fn watch_for(
        activity: &StreamActivity,
        policy: StreamIdlePolicy,
        reasoning_enabled: bool,
    ) -> StreamWatch {
        StreamWatch {
            deadline: None,
            cancel: CancelToken::new(),
            request_cancel: CancelToken::new(),
            activity: activity.clone(),
            policy: Some(policy),
            reasoning_enabled,
            display: Arc::new(NullDisplay),
            identity: Identity::new(
                "profile:test",
                "instance:test",
                1,
                "backend:test",
                "session:s1",
                "branch:b1",
            ),
        }
    }

    fn answered() -> ProviderOutcome {
        ProviderOutcome {
            finish_reason: FinishReason::Stop,
            usage: Usage::reported(10, 10),
            text: "the answer".to_string(),
            reasoning: String::new(),
            tool_calls: Vec::new(),
            attempts: 1,
        }
    }

    /// A stream that stamps the shared clock on the schedule the test declares,
    /// then either answers or hangs forever. The stamp goes through the same
    /// handle the sink would stamp, which is the whole channel the watchdog
    /// reads.
    async fn fake_stream(
        activity: StreamActivity,
        stamps: &[u64],
        answer: Option<ProviderOutcome>,
    ) -> Result<ProviderOutcome, ProviderError> {
        for at_ms in stamps {
            tokio::time::sleep(Duration::from_millis(*at_ms)).await;
            activity.note_valid_chunk(true);
        }
        match answer {
            Some(outcome) => Ok(outcome),
            None => std::future::pending().await,
        }
    }

    #[tokio::test(start_paused = true)]
    async fn silence_before_the_first_chunk_is_cut_at_the_first_response_allowance() {
        let activity = StreamActivity::new();
        let watch = watch_for(&activity, test_policy(), false);
        let drive = drive_stream(fake_stream(activity.clone(), &[], None), &watch).await;
        let StreamDrive::IdleTimeout(fact) = drive else {
            panic!("a stream that never speaks must be cut off: {drive:?}");
        };
        assert_eq!(fact.phase, IdlePhase::BeforeFirstChunk);
        assert_eq!(fact.threshold, Duration::from_millis(100));
        assert!(fact.idle >= Duration::from_millis(100));
        // Booked as a header-stage transport fact: nothing says a status line
        // ever mattered, and the ledger's missing-usage reason follows it.
        let error = fact.provider_error();
        assert_eq!(error.class, ProviderErrorClass::Transport);
        assert_eq!(error.stage, Some(ProviderErrorStage::Header));
    }

    /// The reverse check the whole design owes a slow model: a reasoning
    /// request that speaks at 500 ms is *inside* the thinking allowance and
    /// must pass untouched — even though 500 ms is five times the
    /// first-response threshold the same stream would get without reasoning.
    #[tokio::test(start_paused = true)]
    async fn a_slow_thinker_inside_the_thinking_allowance_is_not_killed() {
        let activity = StreamActivity::new();
        let watch = watch_for(&activity, test_policy(), true);
        let drive = drive_stream(
            fake_stream(activity.clone(), &[500], Some(answered())),
            &watch,
        )
        .await;
        let StreamDrive::Completed(Ok(outcome)) = drive else {
            panic!("a thinker inside its allowance must complete: {drive:?}");
        };
        assert_eq!(outcome.text, "the answer");
    }

    /// The same silence, past the thinking allowance, is a stuck endpoint —
    /// and is booked exactly like a first-response cutoff (nothing produced,
    /// so a re-ask is safe).
    #[tokio::test(start_paused = true)]
    async fn a_thinker_past_the_thinking_allowance_is_cut() {
        let activity = StreamActivity::new();
        let watch = watch_for(&activity, test_policy(), true);
        let drive = drive_stream(fake_stream(activity.clone(), &[], None), &watch).await;
        let StreamDrive::IdleTimeout(fact) = drive else {
            panic!("silence past the thinking allowance must be cut: {drive:?}");
        };
        assert_eq!(fact.phase, IdlePhase::LongThinking);
        assert_eq!(fact.threshold, Duration::from_millis(1_000));
        assert!(fact.idle >= Duration::from_millis(1_000));
    }

    #[tokio::test(start_paused = true)]
    async fn a_mid_stream_silence_is_cut_only_after_allowance_plus_grace() {
        let activity = StreamActivity::new();
        activity.note_valid_chunk(true);
        let watch = watch_for(&activity, test_policy(), false);
        let drive = drive_stream(fake_stream(activity.clone(), &[], None), &watch).await;
        let StreamDrive::IdleTimeout(fact) = drive else {
            panic!("a mid-stream silence must be cut after its grace: {drive:?}");
        };
        assert_eq!(fact.phase, IdlePhase::MidStream);
        assert_eq!(
            fact.provider_error().stage,
            Some(ProviderErrorStage::Stream)
        );
        // The cutoff came after the allowance *and* the bounded wait — the
        // grace is the whole reason this phase differs from the first two.
        assert!(fact.idle >= Duration::from_millis(100));
        assert!(fact.waited_grace >= Duration::from_millis(60));
        assert!(fact
            .terminal_detail("not retried")
            .contains("stays with the user"));
    }

    /// A chunk inside the grace window re-arms the whole episode: the stream
    /// below crosses the allowance once, speaks during the wait, and then
    /// answers. Nothing may fire.
    #[tokio::test(start_paused = true)]
    async fn a_chunk_during_grace_re_arms_the_wait() {
        let activity = StreamActivity::new();
        activity.note_valid_chunk(true);
        let watch = watch_for(&activity, test_policy(), false);
        // Silent for 130 ms (past the 100 ms allowance, inside the 60 ms
        // grace), then a chunk, then the answer 20 ms later.
        let drive = drive_stream(
            fake_stream(activity.clone(), &[130, 20], Some(answered())),
            &watch,
        )
        .await;
        let StreamDrive::Completed(Ok(_)) = drive else {
            panic!("a chunk during grace must re-arm, not fire: {drive:?}");
        };
    }

    /// The regression guard: a stream that stays inside every allowance comes
    /// through with its exact outcome — the watchdog is an observer until a
    /// threshold is crossed.
    #[tokio::test(start_paused = true)]
    async fn a_stream_inside_every_allowance_is_untouched() {
        let activity = StreamActivity::new();
        let watch = watch_for(&activity, test_policy(), false);
        let expected = answered();
        let drive = drive_stream(
            fake_stream(activity.clone(), &[10, 10, 10], Some(expected.clone())),
            &watch,
        )
        .await;
        let StreamDrive::Completed(Ok(outcome)) = drive else {
            panic!("a healthy stream must pass through untouched: {drive:?}");
        };
        assert_eq!(outcome, expected);
    }

    /// An erroring stream comes through with its exact error: the watchdog
    /// does not re-classify what the provider already pronounced on.
    #[tokio::test(start_paused = true)]
    async fn a_failing_stream_keeps_its_own_error() {
        let activity = StreamActivity::new();
        let watch = watch_for(&activity, test_policy(), false);
        let drive = drive_stream(
            async {
                Err(ProviderError::new(
                    ProviderErrorClass::ServerError,
                    "HTTP 500",
                ))
            },
            &watch,
        )
        .await;
        let StreamDrive::Completed(Err(error)) = drive else {
            panic!("the provider's own failure must pass through: {drive:?}");
        };
        assert_eq!(error.class, ProviderErrorClass::ServerError);
    }

    /// A provider that honours the token (the port contract's requirement) is
    /// not slowed by the watchdog: its own cancel exit comes through at the
    /// moment it fires, not at the next tick and not at the threshold.
    #[tokio::test(start_paused = true)]
    async fn a_provider_reported_cancel_during_silence_preserves_http_attempts() {
        let activity = StreamActivity::new();
        let watch = watch_for(&activity, test_policy(), false);
        let cancel = pet_kernel::CancelToken::new();
        let token = cancel.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(100)).await;
            token.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        });
        let provider = async move {
            tokio::select! {
                biased;
                _ = cancel.cancelled() => Err(ProviderError::cancelled().with_attempts(3)),
                _ = std::future::pending::<()>() => unreachable!("only the token ends this"),
            }
        };
        let drive = drive_stream(provider, &watch).await;
        let StreamDrive::Completed(Err(error)) = drive else {
            panic!("the provider's own cancel must pass through: {drive:?}");
        };
        assert_eq!(error.class, ProviderErrorClass::Cancelled);
        assert_eq!(error.attempts, 3, "the provider spent three HTTP attempts");
    }

    #[tokio::test]
    async fn a_stop_before_first_poll_prevents_dispatch() {
        let watch = watch_for(&StreamActivity::new(), test_policy(), false);
        watch.cancel.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        let dispatched = std::sync::atomic::AtomicBool::new(false);
        let request_cancel = watch.request_cancel.clone();
        let drive = drive_stream(
            async {
                if request_cancel.is_cancelled() {
                    return Err(ProviderError::cancelled().with_attempts(0));
                }
                dispatched.store(true, std::sync::atomic::Ordering::SeqCst);
                Ok(answered())
            },
            &watch,
        )
        .await;
        assert!(!dispatched.load(std::sync::atomic::Ordering::SeqCst));
        assert!(matches!(drive, StreamDrive::Completed(Err(_))));
    }

    /// The pre-watchdog bound still works, unchanged: with the watchdog's
    /// allowances wider than the deadline, the deadline is what fires.
    #[tokio::test(start_paused = true)]
    async fn the_caller_s_deadline_still_wins_when_it_is_the_tighter_bound() {
        let activity = StreamActivity::new();
        let mut watch = watch_for(&activity, test_policy(), false);
        watch.deadline = Some(Duration::from_millis(50));
        let drive = drive_stream(fake_stream(activity.clone(), &[], None), &watch).await;
        assert!(
            matches!(drive, StreamDrive::Deadline),
            "a tighter deadline must fire before the watchdog: {drive:?}"
        );
    }

    /// A policy of all zeros is the pre-watchdog loop: no timer is added and a
    /// hanging stream is ended only by the deadline it always had.
    #[tokio::test(start_paused = true)]
    async fn a_disabled_watchdog_adds_no_timer() {
        let activity = StreamActivity::new();
        let mut watch = watch_for(
            &activity,
            StreamIdlePolicy {
                first_response_ms: 0,
                mid_stream_ms: 0,
                mid_stream_grace_ms: 0,
                thinking_ms: 0,
            },
            false,
        );
        assert!(watch.policy.and_then(|policy| policy.tick()).is_none());
        watch.deadline = Some(Duration::from_millis(40));
        let drive = drive_stream(fake_stream(activity.clone(), &[], None), &watch).await;
        assert!(matches!(drive, StreamDrive::Deadline));
    }

    /// When the watchdog fires, the stream future is dropped inside the same
    /// call — the connection a real adapter holds closes there, and nothing is
    /// left polling it afterwards.
    #[tokio::test(start_paused = true)]
    async fn a_cutoff_drops_the_stream_future() {
        struct Dropped(Arc<Mutex<bool>>);
        impl Future for Dropped {
            type Output = Result<ProviderOutcome, ProviderError>;
            fn poll(
                self: std::pin::Pin<&mut Self>,
                _cx: &mut std::task::Context<'_>,
            ) -> std::task::Poll<Self::Output> {
                std::task::Poll::Pending
            }
        }
        impl Drop for Dropped {
            fn drop(&mut self) {
                *self.0.lock().expect("flag") = true;
            }
        }
        let dropped = Arc::new(Mutex::new(false));
        let activity = StreamActivity::new();
        let watch = watch_for(&activity, test_policy(), false);
        activity.note_valid_chunk(true);
        let drive = drive_stream(Dropped(dropped.clone()), &watch).await;
        assert!(matches!(drive, StreamDrive::IdleTimeout(_)));
        assert!(watch.request_cancel.is_cancelled());
        assert!(
            *dropped.lock().expect("flag"),
            "the stream future must be dropped with the cutoff"
        );
    }

    #[test]
    fn the_phase_is_classified_from_observed_facts_only() {
        assert_eq!(phase_for(false, false), IdlePhase::BeforeFirstChunk);
        assert_eq!(phase_for(false, true), IdlePhase::LongThinking);
        // Once output arrived, the phase is mid-stream — reasoning is
        // a pre-first-chunk concept only.
        assert_eq!(phase_for(true, false), IdlePhase::MidStream);
        assert_eq!(phase_for(true, true), IdlePhase::MidStream);
    }

    #[test]
    fn the_default_policy_uses_the_300_second_allowances() {
        let policy = StreamIdlePolicy::default();
        assert_eq!(policy.first_response_ms, 300_000);
        assert_eq!(policy.mid_stream_ms, 300_000);
        assert_eq!(policy.thinking_ms, 300_000);
        assert_eq!(policy.mid_stream_grace_ms, 30_000);
    }

    /// A slow thinker is not cut inside the 300 s default allowance, and every valid
    /// chunk resets the silence clock — a stream that keeps producing chunks survives
    /// well past any old whole-request deadline.
    #[tokio::test(start_paused = true)]
    async fn a_slow_thinker_and_ongoing_chunks_survive_the_default_allowances() {
        let activity = StreamActivity::new();
        let watch = watch_for(&activity, StreamIdlePolicy::default(), true);
        let stamps = [250_000u64, 250_000, 250_000, 250_000];
        let drive = drive_stream(
            fake_stream(activity.clone(), &stamps, Some(answered())),
            &watch,
        )
        .await;
        let StreamDrive::Completed(Ok(outcome)) = drive else {
            panic!("valid chunks must keep the stream alive: {drive:?}");
        };
        assert_eq!(outcome.text, "the answer");
    }

    /// Complete silence is still cut at the 300 s default, exactly as the policy states.
    #[tokio::test(start_paused = true)]
    async fn complete_silence_is_cut_at_the_300_second_default() {
        let activity = StreamActivity::new();
        let watch = watch_for(&activity, StreamIdlePolicy::default(), true);
        let drive = drive_stream(fake_stream(activity.clone(), &[], None), &watch).await;
        let StreamDrive::IdleTimeout(fact) = drive else {
            panic!("300 s of silence must be cut: {drive:?}");
        };
        assert_eq!(fact.phase, IdlePhase::LongThinking);
        assert_eq!(fact.threshold, Duration::from_millis(300_000));
        assert!(fact.idle >= Duration::from_millis(300_000));
    }

    /// A mid-stream silence waits through the 30 s default grace after the 300 s
    /// allowance before the cutoff is declared.
    #[tokio::test(start_paused = true)]
    async fn a_mid_stream_silence_uses_the_30_second_default_grace() {
        let activity = StreamActivity::new();
        activity.note_valid_chunk(true);
        let watch = watch_for(&activity, StreamIdlePolicy::default(), false);
        let drive = drive_stream(fake_stream(activity.clone(), &[], None), &watch).await;
        let StreamDrive::IdleTimeout(fact) = drive else {
            panic!("mid-stream silence must cut after allowance and grace: {drive:?}");
        };
        assert_eq!(fact.phase, IdlePhase::MidStream);
        assert!(fact.waited_grace >= Duration::from_millis(30_000));
    }

    #[test]
    fn the_tick_tracks_the_smallest_enabled_allowance() {
        let policy = test_policy();
        assert_eq!(
            policy.tick(),
            Some((Duration::from_millis(100) / 8).clamp(TICK_FLOOR, TICK_CEILING))
        );
        // …but never above the ceiling with production-scale allowances.
        assert_eq!(
            StreamIdlePolicy::default().tick(),
            Some(TICK_CEILING.min(Duration::from_millis(DEFAULT_FIRST_RESPONSE_MS) / 8)),
        );
    }
}
