//! The scripted provider: a real [`Provider`] whose token stream is a script.
//!
//! It streams character chunks with real delays, honours cancellation between
//! *and during* chunks (the port contract's requirement, which the real
//! adapters meet by racing the token against every read), and counts every
//! call — which is what makes "no model call after a cancel" a
//! machine-checkable assertion instead of a promise.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::Duration;

use tokio::sync::Notify;

use serde::{Deserialize, Serialize};
use serde_json::Value;

use pet_kernel::ports::{
    BoxFut, FinishReason, Provider, ProviderError, ProviderErrorClass, ProviderOutcome,
    ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::CancelToken;
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ScriptedToolCall {
    pub name: String,
    pub arguments: Value,
    #[serde(default)]
    pub delay_ms: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ScriptedTurn {
    #[serde(default)]
    pub text: String,
    #[serde(default)]
    pub reasoning: String,
    #[serde(default)]
    pub tool_calls: Vec<ScriptedToolCall>,
    /// `stop`, `length`, `tool_use`, `content_filter`, `error`.
    #[serde(default)]
    pub finish_reason: Option<String>,
    /// Delay before the first delta, in milliseconds.
    #[serde(default)]
    pub delay_ms: Option<u64>,
    /// Characters per emitted chunk.
    #[serde(default)]
    pub chunk_chars: Option<usize>,
    /// Delay between chunks, in milliseconds. Gives a test control over pacing.
    #[serde(default)]
    pub chunk_delay_ms: Option<u64>,
    /// Reported usage for this turn.
    #[serde(default)]
    pub input_tokens: Option<u64>,
    #[serde(default)]
    pub output_tokens: Option<u64>,
    /// Fail instead of answering, with this message.
    #[serde(default)]
    pub fail: Option<String>,
    /// The class a [`fail`](ScriptedTurn::fail) is reported under.
    ///
    /// `None` is [`ProviderErrorClass::Internal`], which is what a bare `fail` has always
    /// produced and still produces. It is deliberately **not** part of the script format:
    /// the kernel's class has no string spelling (nothing on the wire names it), so a class
    /// only exists on a turn built in code, and a script read from JSON keeps the `Internal`
    /// every scripted failure had before this field. [`ScriptedTurn::fail_with`] is the way
    /// to state one.
    #[serde(skip)]
    pub fail_class: Option<ProviderErrorClass>,
}

impl ScriptedTurn {
    pub fn text(text: &str) -> ScriptedTurn {
        ScriptedTurn {
            text: text.to_string(),
            reasoning: String::new(),
            tool_calls: Vec::new(),
            finish_reason: Some("stop".to_string()),
            delay_ms: None,
            chunk_chars: Some(8),
            chunk_delay_ms: None,
            input_tokens: Some(10),
            output_tokens: Some(10),
            fail: None,
            fail_class: None,
        }
    }

    pub fn tool_use(calls: Vec<ScriptedToolCall>) -> ScriptedTurn {
        ScriptedTurn {
            text: String::new(),
            reasoning: String::new(),
            tool_calls: calls,
            finish_reason: Some("tool_use".to_string()),
            delay_ms: None,
            chunk_chars: Some(8),
            chunk_delay_ms: None,
            input_tokens: Some(10),
            output_tokens: Some(10),
            fail: None,
            fail_class: None,
        }
    }

    pub fn reasoning_only_length(reasoning: &str) -> ScriptedTurn {
        ScriptedTurn {
            text: String::new(),
            reasoning: reasoning.to_string(),
            tool_calls: Vec::new(),
            finish_reason: Some("length".to_string()),
            delay_ms: None,
            chunk_chars: Some(8),
            chunk_delay_ms: None,
            input_tokens: Some(10),
            output_tokens: Some(64),
            fail: None,
            fail_class: None,
        }
    }

    pub fn length_with_text(text: &str) -> ScriptedTurn {
        ScriptedTurn {
            text: text.to_string(),
            reasoning: String::new(),
            tool_calls: Vec::new(),
            finish_reason: Some("length".to_string()),
            delay_ms: None,
            chunk_chars: Some(8),
            chunk_delay_ms: None,
            input_tokens: Some(10),
            output_tokens: Some(64),
            fail: None,
            fail_class: None,
        }
    }

    /// A turn that fails instead of answering, under [`ProviderErrorClass::Internal`].
    ///
    /// Unchanged on purpose: every caller that only wants "this request broke" keeps the
    /// class it always got. [`ScriptedTurn::fail_with`] is the one that states a class.
    pub fn failing(message: &str) -> ScriptedTurn {
        ScriptedTurn {
            text: String::new(),
            reasoning: String::new(),
            tool_calls: Vec::new(),
            finish_reason: None,
            delay_ms: None,
            chunk_chars: None,
            chunk_delay_ms: None,
            input_tokens: None,
            output_tokens: None,
            fail: Some(message.to_string()),
            fail_class: None,
        }
    }

    /// Fail instead of answering, under the class the caller names.
    ///
    /// Why this exists: a class is not decoration, because several paths are only reachable
    /// for one of them. `pet_kernel::overflow::classify` reads a failure as "the prompt does
    /// not fit" **only** when the class is [`ProviderErrorClass::RequestRejected`] — any
    /// other class is somebody else's verdict and is never treated as a window overrun — so
    /// before this a scripted provider could not make a turn compact its history at all.
    /// That path had to be tested against a real socket producing the real HTTP shape, or
    /// not at all. `fail_with` is what lets a fixture walk it: it produces a rejection with
    /// the endpoint's own words (`context_length_exceeded`, `prompt_too_long`, …), which the
    /// loop then recovers from by folding the history it already wrote.
    ///
    /// [`ProviderErrorClass::RequestRejected`]: ProviderErrorClass::RequestRejected
    pub fn fail_with(class: ProviderErrorClass, message: impl Into<String>) -> ScriptedTurn {
        ScriptedTurn {
            text: String::new(),
            reasoning: String::new(),
            tool_calls: Vec::new(),
            finish_reason: None,
            delay_ms: None,
            chunk_chars: None,
            chunk_delay_ms: None,
            input_tokens: None,
            output_tokens: None,
            fail: Some(message.into()),
            fail_class: Some(class),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Script {
    pub provider_id: String,
    pub model_id: String,
    /// Turns served in order. The last turn repeats once the script is exhausted,
    /// so a loop that keeps calling does not fail with "no script".
    pub turns: Vec<ScriptedTurn>,
    /// The window the scripted model declares.
    ///
    /// Present when the script was built in code ([`Script::new`] states
    /// [`ScriptedProvider::TEST_LIMITS`]). A script read from a file must declare
    /// its own, because a provider that answers `None` makes the loop refuse the
    /// turn: the test affordance is explicit in the script, never a window the
    /// loop invents.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub limits: Option<pet_kernel::ports::ModelLimits>,
    /// What this scripted model declares about its capabilities.
    ///
    /// Read as a raw descriptor so the script format can spell a state either way
    /// (`true`/`"supported"`); absent means every capability is unknown, which is what a
    /// fixture that does not care about them gets for free.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub capabilities: Option<Value>,
}

impl Script {
    pub fn new(turns: Vec<ScriptedTurn>) -> Script {
        Script {
            provider_id: "test-scripted".to_string(),
            model_id: "test-model".to_string(),
            turns,
            limits: Some(ScriptedProvider::TEST_LIMITS),
            capabilities: None,
        }
    }

    /// States the window this script's model declares, for a test that has to
    /// exercise a specific one (32k, 128k, or one too small for the prompt).
    pub fn with_limits(mut self, limits: pet_kernel::ports::ModelLimits) -> Script {
        self.limits = Some(limits);
        self
    }

    /// States what this scripted model can do, for a test that has to exercise a wire
    /// decision (an image part, withheld tools, reasoning off).
    pub fn with_capabilities(
        mut self,
        capabilities: pet_kernel::ports::ModelCapabilities,
    ) -> Script {
        self.capabilities = Some(serde_json::json!({
            "imageInput": capabilities.image_input.as_str(),
            "toolCalling": capabilities.tool_calling.as_str(),
            "thinking": capabilities.thinking.as_str(),
        }));
        self
    }

    pub fn from_json(text: &str) -> Result<Script, String> {
        serde_json::from_str(text).map_err(|error| error.to_string())
    }

    pub fn to_json(&self) -> String {
        serde_json::to_string_pretty(self).expect("script serializes")
    }
}

pub struct ScriptedProvider {
    script: Script,
    remaining: Mutex<VecDeque<ScriptedTurn>>,
    calls: AtomicUsize,
    call_started: Notify,
    last_turn: Mutex<Option<ScriptedTurn>>,
    last_request: Mutex<Option<ProviderRequest>>,
    requests: Mutex<Vec<ProviderRequest>>,
}

impl ScriptedProvider {
    /// The window a scripted model declares when the script does not state one.
    ///
    /// This belongs to the scripted provider, not to the loop: it is a stated
    /// capability of the test model, and a test that needs a different window
    /// says so with [`Script::with_limits`].
    pub const TEST_LIMITS: pet_kernel::ports::ModelLimits = pet_kernel::ports::ModelLimits {
        context_window: 131_072,
        max_output_tokens: 8_192,
    };

    pub fn new(script: Script) -> ScriptedProvider {
        let remaining: VecDeque<ScriptedTurn> = script.turns.iter().cloned().collect();
        ScriptedProvider {
            script,
            remaining: Mutex::new(remaining),
            calls: AtomicUsize::new(0),
            call_started: Notify::new(),
            last_turn: Mutex::new(None),
            last_request: Mutex::new(None),
            requests: Mutex::new(Vec::new()),
        }
    }

    /// The last request the loop sent, so a test can assert what the model was
    /// actually asked (the derived output ceiling, the replayed context) instead
    /// of trusting what the harness reports afterwards.
    pub fn last_request(&self) -> Option<ProviderRequest> {
        self.last_request.lock().expect("request lock").clone()
    }

    /// Every request this provider was handed, in order.
    ///
    /// `last_request` answers "what did the model see at the end"; a rule about what
    /// **changed between two requests of one turn** (a cached prefix, an environment line, a
    /// replayed block) can only be checked against both of them, and a test that has to
    /// capture the snapshot itself is a test that can capture it at the wrong moment.
    pub fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests lock").clone()
    }

    /// Number of times `stream` was entered. The cancellation test asserts this
    /// does not move after the cancel ack.
    pub fn call_count(&self) -> usize {
        self.calls.load(Ordering::SeqCst)
    }

    pub async fn wait_for_call(&self) {
        loop {
            let notified = self.call_started.notified();
            if self.call_count() > 0 {
                return;
            }
            notified.await;
        }
    }

    pub fn script(&self) -> &Script {
        &self.script
    }

    fn next_turn(&self) -> ScriptedTurn {
        let mut remaining = self.remaining.lock().expect("script lock");
        if let Some(turn) = remaining.pop_front() {
            *self.last_turn.lock().expect("turn lock") = Some(turn.clone());
            return turn;
        }
        // Repeat the final turn: an exhausted script must not turn into a
        // provider error that hides what the harness did.
        self.last_turn
            .lock()
            .expect("turn lock")
            .clone()
            .or_else(|| self.script.turns.last().cloned())
            .unwrap_or_else(|| ScriptedTurn::text(""))
    }
}

impl Provider for ScriptedProvider {
    fn provider_id(&self) -> &str {
        &self.script.provider_id
    }

    fn default_model_id(&self) -> &str {
        &self.script.model_id
    }

    fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
        self.script.limits
    }

    fn model_capabilities(&self) -> Option<pet_kernel::ports::ModelCapabilities> {
        let limits = self.script.limits?;
        let declared = self
            .script
            .capabilities
            .as_ref()
            .map(crate::capabilities::DeclaredCapabilities::from_descriptor)
            .unwrap_or_default();
        Some(pet_kernel::ports::ModelCapabilities::declared(
            limits,
            declared
                .image_input
                .unwrap_or(pet_kernel::ports::CapabilityState::Unknown),
            declared
                .tool_calling
                .unwrap_or(pet_kernel::ports::CapabilityState::Unknown),
            declared
                .thinking
                .unwrap_or(pet_kernel::ports::CapabilityState::Unknown),
        ))
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.calls.fetch_add(1, Ordering::SeqCst);
            self.call_started.notify_waiters();
            *self.last_request.lock().expect("request lock") = Some(request.clone());
            self.requests
                .lock()
                .expect("requests lock")
                .push(request.clone());
            if cancel.is_cancelled() {
                // Refusing before the first delta is the whole point: a cancelled
                // turn must not reach the model at all.
                return Err(ProviderError::cancelled());
            }
            let turn = self.next_turn();
            if let Some(delay) = turn.delay_ms {
                if !pace(&cancel, delay).await {
                    return Err(ProviderError::cancelled());
                }
            }
            if let Some(message) = &turn.fail {
                return Err(ProviderError::new(
                    // A bare `fail` has no class of its own: `Internal` is what every
                    // scripted failure meant before a class could be stated.
                    turn.fail_class.unwrap_or(ProviderErrorClass::Internal),
                    message.clone(),
                ));
            }
            let chunk = turn.chunk_chars.unwrap_or(8).max(1);
            let chunk_delay = turn.chunk_delay_ms.unwrap_or(0);
            let mut reasoning = String::new();
            for piece in split_chunks(&turn.reasoning, chunk) {
                if cancel.is_cancelled() {
                    return Err(ProviderError::cancelled());
                }
                sink.on_reasoning(piece);
                reasoning.push_str(piece);
                if !pace(&cancel, chunk_delay).await {
                    return Err(ProviderError::cancelled());
                }
            }
            let mut text = String::new();
            for piece in split_chunks(&turn.text, chunk) {
                if cancel.is_cancelled() {
                    return Err(ProviderError::cancelled());
                }
                sink.on_text(piece);
                text.push_str(piece);
                if !pace(&cancel, chunk_delay).await {
                    return Err(ProviderError::cancelled());
                }
            }
            let mut tool_calls = Vec::new();
            for (index, call) in turn.tool_calls.iter().enumerate() {
                if let Some(delay) = call.delay_ms {
                    if !pace(&cancel, delay).await {
                        return Err(ProviderError::cancelled());
                    }
                }
                let draft = ToolCallDraft {
                    call_index: index as u32,
                    tool_name: call.name.clone(),
                    arguments: call.arguments.clone(),
                };
                sink.on_tool_call(draft.clone());
                tool_calls.push(draft);
            }
            // A scripted turn is a provider stand-in: it reports the counts the
            // script declares and nothing else. Inventing an estimate here made an
            // unmeasured turn look measured, which is exactly what the usage channel
            // has to keep apart.
            let usage = match (turn.input_tokens, turn.output_tokens) {
                (Some(input_tokens), Some(output_tokens)) => {
                    Usage::reported(input_tokens, output_tokens)
                }
                _ => Usage::missing(pet_kernel::ports::USAGE_MISSING_PROVIDER_DID_NOT_REPORT),
            };
            sink.on_usage(usage.clone());
            let finish = match turn.finish_reason.as_deref() {
                Some("length") => FinishReason::Length,
                Some("tool_use") => FinishReason::ToolUse,
                Some("content_filter") => FinishReason::ContentFilter,
                Some("error") => FinishReason::Error,
                Some("cancelled") => FinishReason::Cancelled,
                _ => {
                    if tool_calls.is_empty() {
                        FinishReason::Stop
                    } else {
                        FinishReason::ToolUse
                    }
                }
            };
            Ok(ProviderOutcome {
                finish_reason: finish,
                usage,
                text,
                reasoning,
                tool_calls,
                // A scripted turn is one response; it never retries, so it spends one
                // attempt and says so rather than leaving the count to be guessed.
                attempts: 1,
            })
        })
    }
}

/// Waits out one scripted delay, answering the cancel token the way the port
/// contract requires every provider to: immediately, not when the sleep ends.
/// `false` means the token fired.
///
/// The real adapters race the token against every chunk read; a scripted sleep
/// that ignores it would make the double *slower to stop* than the thing it
/// stands in for, and any loop-level guarantee proven against this provider
/// (cancel during a silent stretch is immediate) would be measuring the wrong
/// fact.
async fn pace(cancel: &CancelToken, delay_ms: u64) -> bool {
    if delay_ms == 0 {
        tokio::task::yield_now().await;
        return !cancel.is_cancelled();
    }
    tokio::select! {
        biased;
        _ = cancel.cancelled() => false,
        _ = tokio::time::sleep(Duration::from_millis(delay_ms)) => true,
    }
}

fn split_chunks(text: &str, size: usize) -> Vec<&str> {
    if text.is_empty() {
        return Vec::new();
    }
    let chars: Vec<(usize, char)> = text.char_indices().collect();
    let mut out = Vec::new();
    let mut start = 0;
    let mut counter = 0;
    for (index, (byte_index, _)) in chars.iter().enumerate() {
        counter += 1;
        if counter == size || index + 1 == chars.len() {
            let end = chars
                .get(index + 1)
                .map(|(next, _)| *next)
                .unwrap_or(text.len());
            out.push(&text[start..end]);
            start = end;
            counter = 0;
        }
        let _ = byte_index;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::ports::{RecordingSink, UsageSource};

    fn request() -> ProviderRequest {
        ProviderRequest {
            request_id: "request:r1".to_string(),
            provider_id: "test-scripted".to_string(),
            model_id: "test-model".to_string(),
            messages: vec![pet_kernel::ports::ChatMessage::new(
                pet_kernel::ports::Role::User,
                "hello",
            )],
            tools: vec![],
            max_tokens: 128,
            reasoning_enabled: true,
            attempts_remaining: u32::MAX,
            deadline_ms: None,
        }
    }

    #[tokio::test]
    async fn the_script_streams_text_and_counts_calls() {
        let provider = ScriptedProvider::new(Script::new(vec![ScriptedTurn {
            text: "hello world".to_string(),
            ..ScriptedTurn::text("hello world")
        }]));
        let mut sink = RecordingSink::default();
        let outcome = provider
            .stream(request(), &mut sink, CancelToken::new())
            .await
            .expect("stream");
        assert_eq!(outcome.text, "hello world");
        assert_eq!(outcome.finish_reason, FinishReason::Stop);
        assert_eq!(sink.text, "hello world");
        assert_eq!(provider.call_count(), 1);
    }

    /// A declared count is the script's stand-in for a provider report, and it is
    /// measured — not estimated.
    #[tokio::test]
    async fn a_declared_count_is_reported_as_a_measurement() {
        let provider = ScriptedProvider::new(Script::new(vec![ScriptedTurn {
            input_tokens: Some(1_200),
            output_tokens: Some(34),
            ..ScriptedTurn::text("counted")
        }]));
        let mut sink = RecordingSink::default();
        let outcome = provider
            .stream(request(), &mut sink, CancelToken::new())
            .await
            .expect("stream");
        assert_eq!(outcome.usage.source, UsageSource::ProviderReported);
        assert_eq!(outcome.usage.measured_total(), Some(1_234));
        assert_eq!(outcome.usage.cached_input_tokens, None);
    }

    /// The defect this pins: a script that declares no counts used to have its
    /// char/4 guess reported through the usage channel as if the provider had said
    /// it, so a "measured" turn was really an estimate nobody could tell apart.
    #[tokio::test]
    async fn an_undeclared_count_is_an_absent_measurement_not_an_estimate() {
        let provider = ScriptedProvider::new(Script::new(vec![ScriptedTurn {
            input_tokens: None,
            output_tokens: None,
            ..ScriptedTurn::text("hello there, this answer is long enough to matter")
        }]));
        let mut sink = RecordingSink::default();
        let outcome = provider
            .stream(request(), &mut sink, CancelToken::new())
            .await
            .expect("stream");
        let usage = &outcome.usage;
        assert_eq!(usage.source, UsageSource::ProviderMissing);
        assert!(!usage.is_measured());
        assert_eq!(usage.measured_total(), None);
        assert_eq!(
            usage.total(),
            0,
            "an estimate must never travel through the usage channel"
        );
        assert_eq!(
            usage
                .missing
                .as_ref()
                .map(|missing| missing.reason.as_str()),
            Some(pet_kernel::ports::USAGE_MISSING_PROVIDER_DID_NOT_REPORT)
        );
    }

    /// Half a count is not a measurement either: the script states both or neither.
    #[tokio::test]
    async fn a_half_declared_count_is_not_treated_as_a_measurement() {
        let provider = ScriptedProvider::new(Script::new(vec![ScriptedTurn {
            input_tokens: Some(900),
            output_tokens: None,
            ..ScriptedTurn::text("half")
        }]));
        let mut sink = RecordingSink::default();
        let outcome = provider
            .stream(request(), &mut sink, CancelToken::new())
            .await
            .expect("stream");
        assert_eq!(outcome.usage.source, UsageSource::ProviderMissing);
        assert_eq!(outcome.usage.measured_total(), None);
        assert_eq!(outcome.usage.input_tokens, 0);
    }

    #[tokio::test]
    async fn a_cancelled_token_prevents_the_call() {
        let provider = ScriptedProvider::new(Script::new(vec![ScriptedTurn::text("never")]));
        let cancel = CancelToken::new();
        cancel.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        let mut sink = RecordingSink::default();
        let error = provider
            .stream(request(), &mut sink, cancel)
            .await
            .expect_err("must not answer");
        assert_eq!(
            error.class,
            pet_kernel::ports::ProviderErrorClass::Cancelled
        );
        assert_eq!(
            provider.call_count(),
            1,
            "the refused attempt is still counted"
        );
        assert!(sink.text.is_empty());
    }

    #[tokio::test]
    async fn cancelling_mid_stream_stops_the_deltas() {
        let provider = ScriptedProvider::new(Script::new(vec![ScriptedTurn {
            text: "a".repeat(200),
            delay_ms: Some(10),
            chunk_chars: Some(1),
            chunk_delay_ms: Some(2),
            ..ScriptedTurn::text("x")
        }]));
        let cancel = CancelToken::new();
        let token = cancel.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(40)).await;
            token.cancel("user_stop", "2026-01-01T00:00:00.000Z");
        });
        let mut sink = RecordingSink::default();
        let error = provider
            .stream(request(), &mut sink, cancel)
            .await
            .expect_err("cancelled mid stream");
        assert_eq!(
            error.class,
            pet_kernel::ports::ProviderErrorClass::Cancelled
        );
        assert!(sink.text.len() < 200, "only a prefix was delivered");
    }

    #[tokio::test]
    async fn tool_calls_are_delivered_with_their_arguments() {
        let provider = ScriptedProvider::new(Script::new(vec![ScriptedTurn::tool_use(vec![
            ScriptedToolCall {
                name: "fs.read".to_string(),
                arguments: serde_json::json!({"path": "C:/work/a.txt"}),
                delay_ms: None,
            },
        ])]));
        let mut sink = RecordingSink::default();
        let outcome = provider
            .stream(request(), &mut sink, CancelToken::new())
            .await
            .expect("stream");
        assert_eq!(outcome.finish_reason, FinishReason::ToolUse);
        assert_eq!(outcome.tool_calls.len(), 1);
        assert_eq!(outcome.tool_calls[0].tool_name, "fs.read");
        assert_eq!(sink.tool_calls.len(), 1);
    }

    #[tokio::test]
    async fn an_exhausted_script_repeats_its_last_turn() {
        let provider = ScriptedProvider::new(Script::new(vec![ScriptedTurn::text("only")]));
        for _ in 0..3 {
            let mut sink = RecordingSink::default();
            let outcome = provider
                .stream(request(), &mut sink, CancelToken::new())
                .await
                .expect("stream");
            assert_eq!(outcome.text, "only");
        }
        assert_eq!(provider.call_count(), 3);
    }

    #[test]
    fn chunks_split_on_character_boundaries() {
        let parts = split_chunks("abcdefg", 3);
        assert_eq!(parts, vec!["abc", "def", "g"]);
        let unicode = split_chunks("aé漢", 2);
        assert_eq!(unicode.concat(), "aé漢");
    }

    #[test]
    fn a_script_round_trips_through_json() {
        let script = Script::new(vec![ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: serde_json::json!({"path": "C:/work/a.txt", "content": "x"}),
            delay_ms: Some(1),
        }])]);
        let text = script.to_json();
        let parsed = Script::from_json(&text).expect("parse");
        assert_eq!(parsed, script);
    }
}
