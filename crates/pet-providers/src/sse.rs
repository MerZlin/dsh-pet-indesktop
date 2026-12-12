//! SSE framing, shared by every streaming adapter.
//!
//! This module exists because a second protocol adapter (D2) must not bring a second
//! framer: "how an SSE event is delimited" is a property of Server-Sent Events, not of
//! OpenAI or of Anthropic. Each adapter still owns *what its payloads mean* — that is
//! where the two protocols really differ — but the byte-level rules live here once:
//!
//! * a blank line dispatches the payload accumulated since the last dispatch;
//! * `data:` values accumulate joined by newlines, and a payload that already is a
//!   complete JSON value is dispatched on arrival (an endpoint that omits the blank line
//!   between frames keeps working);
//! * `:`-comments and `event:`/`id:`/`retry:` lines carry no payload;
//! * an optional literal terminator (`[DONE]`) ends the message, and a fragment still
//!   pending at that moment is reported as unreadable rather than silently dropped.
//!
//! The last two rules are why this is a `Frame` enum and not a `Option<String>`: "the
//! endpoint sent something unreadable" and "the endpoint sent nothing" are different
//! facts, and an adapter that files the first as the second completes a broken stream as
//! an ordinary answer (H0-A08).

/// One SSE **event**, framed across its `data:` lines.
#[derive(Clone, Debug, Default)]
pub struct FrameReader {
    /// The `data:` values of the event being accumulated, joined by newlines.
    pending: String,
    /// The literal payload that ends the message, when the protocol has one.
    terminator: Option<&'static str>,
}

/// What one input line produced.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub enum Frame {
    /// No dispatch: a comment, a field this framer ignores, an empty line between
    /// events, or a payload that may still be the first half of a value.
    #[default]
    Nothing,
    /// One complete event payload.
    Payload(String),
    /// The protocol's literal terminator arrived. `leftover` is a fragment that never
    /// became a value before it.
    Terminated { leftover: Option<String> },
    /// A complete line whose payload never formed a value this framer can read.
    Malformed(String),
}

impl Frame {
    /// Whether this frame is a **valid chunk**: proof that the model itself is
    /// still producing, as opposed to the transport merely being alive.
    ///
    /// The definition is deliberately the narrow one, and it lives here because
    /// this enum is the only place that has already separated the two facts:
    ///
    /// * `Payload` counts — a complete event payload was dispatched;
    /// * `Nothing` does not — a keep-alive blank line, a `:` comment or an
    ///   `event:`/`id:`/`retry:` line is the *transport* saying "still here",
    ///   and a proxy that heartbeats faithfully in front of a dead upstream is
    ///   exactly the stuck shape an idle watchdog exists to catch. Counting
    ///   heartbeats would let such a stream look healthy forever;
    /// * `Terminated` does not — the terminator ends the message, and there is
    ///   nothing left to watch once it arrives;
    /// * `Malformed` does not — garbage bytes are not the model talking, and
    ///   the stream's own refusal path already owns that fact (H0-A08).
    ///
    /// What this costs: a slow model that emits only heartbeats for a while is
    /// indistinguishable from a stuck one *at this layer*. That is on purpose —
    /// the allowance for slow thinking belongs to the watchdog's per-phase
    /// thresholds (`crates/pet-loop/src/idle.rs`), not to a wider definition
    /// here, because widening this definition would hide real stalls behind
    /// keep-alive traffic.
    pub fn is_valid_chunk(&self) -> bool {
        matches!(self, Frame::Payload(_))
    }
}

impl FrameReader {
    /// A framer for a protocol with no literal terminator.
    pub fn new() -> FrameReader {
        FrameReader::default()
    }

    /// A framer for a protocol whose message ends with `terminator` (OpenAI's `[DONE]`).
    pub fn with_terminator(terminator: &'static str) -> FrameReader {
        FrameReader {
            pending: String::new(),
            terminator: Some(terminator),
        }
    }

    /// How many bytes are buffered inside one not-yet-dispatched event.
    pub fn pending_len(&self) -> usize {
        self.pending.len()
    }

    /// Feeds one line (with or without its terminator) and reports what it completed.
    pub fn feed(&mut self, line: &str) -> Frame {
        let line = line.trim_end_matches(['\r', '\n']);
        if line.is_empty() {
            // The dispatch point. Nothing pending is a keep-alive blank line.
            if self.pending.is_empty() {
                return Frame::Nothing;
            }
            let payload = std::mem::take(&mut self.pending);
            return match complete_value(&payload) {
                Some(_) => Frame::Payload(payload),
                None => Frame::Malformed(format!(
                    "an SSE event's data lines never formed a JSON value: {}",
                    excerpt(&payload)
                )),
            };
        }
        if line.starts_with(':')
            || line.starts_with("event:")
            || line.starts_with("id:")
            || line.starts_with("retry:")
        {
            // Legal SSE lines that carry no payload. A comment is a comment.
            return Frame::Nothing;
        }
        let Some(payload) = line.strip_prefix("data:") else {
            // An unknown field is ignored, as the SSE dispatcher ignores it.
            return Frame::Nothing;
        };
        let payload = payload.trim();
        if payload.is_empty() {
            // An empty `data:` value contributes an empty line to the payload.
            if !self.pending.is_empty() {
                self.pending.push('\n');
            }
            return Frame::Nothing;
        }
        if self.terminator == Some(payload) {
            let leftover = std::mem::take(&mut self.pending);
            let leftover = if leftover.trim().is_empty() {
                None
            } else {
                Some(leftover)
            };
            return Frame::Terminated { leftover };
        }
        if self.pending.is_empty() {
            // The common case: one event, one line.
            if complete_value(payload).is_some() {
                return Frame::Payload(payload.to_string());
            }
            self.pending.push_str(payload);
            return Frame::Nothing;
        }
        self.pending.push('\n');
        self.pending.push_str(payload);
        if complete_value(&self.pending).is_some() {
            let payload = std::mem::take(&mut self.pending);
            return Frame::Payload(payload);
        }
        Frame::Nothing
    }
}

/// The two byte bounds one SSE response runs under, in the two units that matter.
///
/// Both are about **bytes read from the endpoint**, not about the vendor: one line that never
/// ends (a stuck proxy, a bug that drops `\n`), and one whole answer that keeps talking. The
/// unit of the first is a line because the reader cannot parse before a line ends; the unit of
/// the second is the response because every short, legal frame still costs memory.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StreamBounds {
    /// `maxStreamLineBytes`: the most one line — or one undelivered event — may hold.
    pub line: u64,
    /// `maxStreamBytes`: the most one response may hold, however it is sliced.
    pub response: u64,
}

/// Which bound a stream crossed, with the numbers a refusal has to name.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BoundHit {
    /// The whole response passed [`StreamBounds::response`].
    Stream { total: u64, limit: u64 },
    /// One line grew past [`StreamBounds::line`] with no break in it.
    Line { buffered: u64, limit: u64 },
    /// One SSE event accumulated past [`StreamBounds::line`] without being dispatched.
    Event { pending: u64, limit: u64 },
}

impl BoundHit {
    /// The sentence this hit produces.
    ///
    /// One spelling for every adapter, for the same reason the deadline has one: the fact is
    /// about the bytes this process was asked to hold, and two spellings of it would read as
    /// two different rules. Written to be actionable: which bound, how many bytes, and the
    /// consequence a caller cares about — no tool call from a stream that was cut off.
    pub fn refusal(self) -> String {
        match self {
            BoundHit::Stream { total, limit } => format!(
                "the provider stream sent more than {limit} byte(s) for one response (this \
                 chunk brought it to {total}); the harness refuses to buffer a response past \
                 `maxStreamBytes` and closed the connection. No tool call from this response \
                 was run: a stream that was cut off cannot prove its call set was complete. \
                 Raise the bound only if the endpoint is known to send legitimate answers \
                 this large"
            ),
            BoundHit::Event { pending, limit } => format!(
                "the provider stream buffered {pending} byte(s) inside one SSE event without \
                 dispatching it (its `data:` lines never formed a complete frame); the harness \
                 refuses to buffer one event past `maxStreamLineBytes` ({limit}) and closed the \
                 connection. No tool call from this response was run. The endpoint is not \
                 framing its stream"
            ),
            BoundHit::Line { buffered, limit } => format!(
                "the provider stream sent {buffered} byte(s) without a line break; the harness \
                 refuses to buffer one SSE line past `maxStreamLineBytes` ({limit}) and closed \
                 the connection. No tool call from this response was run. The endpoint is not \
                 framing its stream"
            ),
        }
    }

    /// The class and stage every adapter files this refusal under.
    ///
    /// A bound that fired is a verdict on the response's bytes, never a truncation of what
    /// arrived and never a timeout: a shortened frame can look complete and then be *executed*.
    pub fn class(&self) -> pet_kernel::ports::ProviderErrorClass {
        pet_kernel::ports::ProviderErrorClass::Protocol
    }

    pub fn stage(&self) -> pet_kernel::ports::ProviderErrorStage {
        pet_kernel::ports::ProviderErrorStage::Protocol
    }
}

/// The bytes of one response, cut into lines, with the two bounds applied once.
///
/// This is the half of stream reading that is a property of SSE rather than of a protocol:
/// accumulate a chunk, enforce the whole-response bound, hand out complete lines, and refuse
/// the two ways a single unit can grow without a boundary. Before it existed this loop was
/// copied into each adapter, and the fourth copy is exactly where "which bound counts what"
/// silently becomes two rules.
///
/// What stays in the adapter: reading the next chunk (it races the cancel token and the
/// deadline), and what each line *means*.
pub struct LineBuffer {
    bounds: StreamBounds,
    pending: Vec<u8>,
    total: u64,
}

impl LineBuffer {
    pub fn new(bounds: StreamBounds) -> LineBuffer {
        LineBuffer {
            bounds,
            pending: Vec::new(),
            total: 0,
        }
    }

    /// Adds one chunk, refusing when the response as a whole has passed its bound.
    ///
    /// The check counts the chunk that crossed the bound — that is the number the refusal
    /// names, and reporting the previous total would understate what arrived.
    pub fn push(&mut self, chunk: &[u8]) -> Result<(), BoundHit> {
        self.total = self.total.saturating_add(chunk.len() as u64);
        if self.total > self.bounds.response {
            return Err(BoundHit::Stream {
                total: self.total,
                limit: self.bounds.response,
            });
        }
        self.pending.extend_from_slice(chunk);
        Ok(())
    }

    /// The next complete line, if one arrived.
    ///
    /// Handed out **after** the split, so hundreds of short legal frames never add up to "one
    /// line without a line break" — that ordering is a fixed defect (H0-A21), not a detail.
    pub fn next_line(&mut self) -> Option<String> {
        let newline = self.pending.iter().position(|byte| *byte == b'\n')?;
        let line: Vec<u8> = self.pending.drain(..=newline).collect();
        Some(String::from_utf8_lossy(&line).to_string())
    }

    /// The unterminated bytes left when the body ended, if any.
    ///
    /// Read, not dropped: a body that stops right after the last payload may lose its closing
    /// newline, and the frame is still complete.
    pub fn take_rest(&mut self) -> Option<String> {
        if self.pending.is_empty() {
            return None;
        }
        let rest = std::mem::take(&mut self.pending);
        Some(String::from_utf8_lossy(&rest).to_string())
    }

    /// Refuses the unterminated tail once it has grown past the line bound.
    ///
    /// Only the tail can still grow without a boundary, which is why this is a separate
    /// question from [`LineBuffer::next_line`].
    pub fn check_tail(&self) -> Result<(), BoundHit> {
        let buffered = self.pending.len() as u64;
        if buffered > self.bounds.line {
            return Err(BoundHit::Line {
                buffered,
                limit: self.bounds.line,
            });
        }
        Ok(())
    }

    /// Refuses one event's payload once it has accumulated past the line bound.
    ///
    /// The event is the other unit that grows without a boundary — `data:` lines joined until a
    /// blank line dispatches them — and the framer is what knows how much it holds.
    pub fn check_event(&self, frames: &FrameReader) -> Result<(), BoundHit> {
        let pending = frames.pending_len() as u64;
        if pending > self.bounds.line {
            return Err(BoundHit::Event {
                pending,
                limit: self.bounds.line,
            });
        }
        Ok(())
    }
}

/// One complete SSE data value, or `None` when the bytes so far are not one yet.
pub fn complete_value(payload: &str) -> Option<serde_json::Value> {
    serde_json::from_str::<serde_json::Value>(payload).ok()
}

/// A bounded excerpt of an unreadable payload, for the refusal's own sentence.
///
/// Bounded because the point of the message is to identify the bytes, not to copy a
/// broken endpoint's whole frame into an event.
pub fn excerpt(text: &str) -> String {
    const LIMIT: usize = 160;
    let mut out: String = text.chars().take(LIMIT).collect();
    if text.chars().count() > LIMIT {
        out.push('…');
    }
    out.replace('\n', " ")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_complete_value_is_dispatched_on_arrival() {
        let mut reader = FrameReader::new();
        assert_eq!(
            reader.feed(r#"data: {"a":1}"#),
            Frame::Payload(r#"{"a":1}"#.to_string())
        );
    }

    #[test]
    fn an_incomplete_value_waits_for_the_next_line() {
        let mut reader = FrameReader::new();
        assert_eq!(reader.feed("data: {\"a\":"), Frame::Nothing);
        assert_eq!(
            reader.feed("data: 1}"),
            Frame::Payload("{\"a\":\n1}".to_string())
        );
    }

    #[test]
    fn a_blank_line_dispatches_and_reports_a_fragment_that_never_became_a_value() {
        let mut reader = FrameReader::new();
        assert_eq!(reader.feed("data: not json"), Frame::Nothing);
        match reader.feed("") {
            Frame::Malformed(reason) => assert!(reason.contains("never formed")),
            other => panic!("expected a malformed frame, got {other:?}"),
        }
    }

    #[test]
    fn comments_and_named_fields_carry_no_payload() {
        let mut reader = FrameReader::new();
        for line in [
            ": keep-alive",
            "event: message_stop",
            "id: 3",
            "retry: 500",
            "foo: bar",
        ] {
            assert_eq!(reader.feed(line), Frame::Nothing, "{line}");
        }
    }

    #[test]
    fn an_empty_data_line_contributes_a_newline_to_the_payload() {
        let mut reader = FrameReader::new();
        // The first `data:` cannot be empty or there is nothing to join onto.
        assert_eq!(reader.feed("data: {\"a\":"), Frame::Nothing);
        assert_eq!(reader.feed("data:"), Frame::Nothing);
        assert_eq!(
            reader.feed("data: 1}"),
            Frame::Payload("{\"a\":\n\n1}".to_string())
        );
    }

    #[test]
    fn a_literal_terminator_ends_the_message_and_flags_a_leftover() {
        let mut reader = FrameReader::with_terminator("[DONE]");
        assert_eq!(reader.feed("data: {\"a\""), Frame::Nothing);
        match reader.feed("data: [DONE]") {
            Frame::Terminated { leftover } => {
                assert_eq!(leftover.as_deref(), Some("{\"a\""));
            }
            other => panic!("expected the terminator, got {other:?}"),
        }
    }

    #[test]
    fn a_terminator_with_nothing_pending_has_no_leftover() {
        let mut reader = FrameReader::with_terminator("[DONE]");
        assert_eq!(
            reader.feed("data: [DONE]"),
            Frame::Terminated { leftover: None }
        );
    }

    #[test]
    fn a_reader_without_a_terminator_treats_that_text_as_payload() {
        let mut reader = FrameReader::new();
        assert_eq!(
            reader.feed("data: {\"a\":1}"),
            Frame::Payload("{\"a\":1}".to_string())
        );
        // `[DONE]` is not JSON, so it is a fragment waiting for the rest — never a silent
        // end of message in a protocol that has no such terminator.
        assert_eq!(reader.feed("data: [DONE]"), Frame::Nothing);
        assert_eq!(reader.pending_len(), "[DONE]".len());
    }

    fn bounds(line: u64, response: u64) -> StreamBounds {
        StreamBounds { line, response }
    }

    #[test]
    fn a_response_past_its_bound_names_the_total_that_crossed_it() {
        let mut buffer = LineBuffer::new(bounds(1024, 8));
        assert_eq!(buffer.push(b"12345"), Ok(()));
        let hit = buffer
            .push(b"6789")
            .expect_err("the response crossed its bound");
        assert_eq!(
            hit,
            BoundHit::Stream { total: 9, limit: 8 },
            "the count includes the chunk that crossed the bound"
        );
        assert_eq!(hit.class(), pet_kernel::ports::ProviderErrorClass::Protocol);
        assert!(hit.refusal().contains("maxStreamBytes"));
    }

    #[test]
    fn lines_are_handed_out_after_the_split_so_short_frames_never_look_like_one_long_one() {
        // The fixed defect (H0-A21): measuring the batch of bytes before splitting made
        // hundreds of short, legal frames refuse an answer the endpoint never malformed.
        let mut buffer = LineBuffer::new(bounds(16, 1024 * 1024));
        assert_eq!(buffer.push(b"data: a\ndata: b\ndata: c\n"), Ok(()));
        assert_eq!(buffer.next_line().as_deref(), Some("data: a\n"));
        assert_eq!(buffer.next_line().as_deref(), Some("data: b\n"));
        assert_eq!(buffer.next_line().as_deref(), Some("data: c\n"));
        assert_eq!(buffer.next_line(), None);
        assert_eq!(buffer.check_tail(), Ok(()));
    }

    #[test]
    fn an_unterminated_tail_past_the_line_bound_is_refused() {
        let mut buffer = LineBuffer::new(bounds(4, 1024));
        assert_eq!(buffer.push(b"data: no newline yet"), Ok(()));
        assert_eq!(buffer.next_line(), None);
        let hit = buffer.check_tail().expect_err("the tail has no boundary");
        assert!(matches!(hit, BoundHit::Line { .. }));
        assert!(hit.refusal().contains("without a line break"));
    }

    #[test]
    fn an_event_past_the_line_bound_is_refused_by_the_framer_s_own_count() {
        let buffer = LineBuffer::new(bounds(8, 1024));
        let mut frames = FrameReader::new();
        // Two `data:` lines that never form a JSON value: the framer holds them.
        frames.feed("data: {\"a\":");
        frames.feed("data: 123");
        let hit = buffer
            .check_event(&frames)
            .expect_err("the event is past its bound");
        assert_eq!(
            hit,
            BoundHit::Event {
                pending: frames.pending_len() as u64,
                limit: 8
            }
        );
        assert!(hit.refusal().contains("one SSE event"));
    }

    #[test]
    fn the_unterminated_rest_is_read_once_and_cleared() {
        let mut buffer = LineBuffer::new(bounds(1024, 1024));
        assert_eq!(buffer.push(b"data: {\"a\":1}\n\ndata: [DONE"), Ok(()));
        assert_eq!(buffer.next_line().as_deref(), Some("data: {\"a\":1}\n"));
        assert_eq!(buffer.next_line().as_deref(), Some("\n"));
        assert_eq!(buffer.take_rest().as_deref(), Some("data: [DONE"));
        assert_eq!(buffer.take_rest(), None, "reading it clears it");
    }

    /// The watchdog's definition of "the model is still producing", pinned at the
    /// layer that owns it: a keep-alive stream can look exactly as busy as a stuck
    /// one, and only the payload separates them.
    #[test]
    fn only_a_dispatched_payload_is_a_valid_chunk() {
        let mut reader = FrameReader::with_terminator("[DONE]");
        // Heartbeats of every legal spelling: blank lines, comments, named
        // fields, and half of a value that has not dispatched yet.
        for line in [
            "",
            ": keep-alive",
            "event: message_stop",
            "id: 3",
            "retry: 500",
        ] {
            assert!(
                !reader.feed(line).is_valid_chunk(),
                "{line:?} is the transport talking, not the model"
            );
        }
        assert!(!reader.feed("data: {\"a\":").is_valid_chunk());
        // A complete payload is the model producing something.
        assert!(reader.feed("data: 1}").is_valid_chunk());
        // The terminator ends the message; there is nothing left to watch.
        assert!(!reader.feed("data: [DONE]").is_valid_chunk());
        // Garbage is not the model talking either — its refusal path owns it.
        let mut garbage = FrameReader::new();
        garbage.feed("data: not json");
        assert!(!garbage.feed("").is_valid_chunk());
    }
}
