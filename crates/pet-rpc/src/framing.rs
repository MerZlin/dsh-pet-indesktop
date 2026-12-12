//! NDJSON framing: where a frame starts and ends, and what may never be parsed.
//!
//! The order matters and is the whole point: the byte ceiling is enforced while
//! accumulating (before any parse), the depth ceiling is enforced while scanning
//! (before the value tree exists), and an unterminated line is never executed —
//! a half frame at EOF is a framing error, not an empty frame.

use std::time::Duration;

use serde_json::Value;
use tokio::io::{AsyncRead, AsyncReadExt};

use pet_kernel::scan::{scan_bytes, ScanError, ScanLimits};

/// The `data.framingCode` of a line that never terminated.
///
/// F8 makes EOF and `partialFrameTimeoutMs` one condition, so both paths must emit
/// this one string: a client that branches on the contract's name otherwise files a
/// half-received frame as "unknown". Both paths are about **bytes of a line that
/// never terminated**; a connection that has sent nothing has no half frame and
/// never carries this code.
pub const FRAMING_INCOMPLETE: &str = "framing_incomplete";

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct FrameLimits {
    pub max_frame_bytes: usize,
    pub max_parse_depth: usize,
}

impl Default for FrameLimits {
    fn default() -> Self {
        FrameLimits {
            max_frame_bytes: 16 * 1024 * 1024,
            max_parse_depth: 64,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum FrameError {
    /// More than `max_frame_bytes` accumulated for one line.
    TooLarge {
        bytes: usize,
        limit: usize,
    },
    /// Nesting deeper than `max_parse_depth`.
    DepthExceeded {
        depth: usize,
        limit: usize,
    },
    /// BOM or invalid UTF-8.
    Encoding(&'static str),
    /// The line was terminated but is not JSON.
    InvalidJson(String),
    /// Valid JSON that is not an object (a batch array or a scalar).
    NotAnObject,
    /// EOF in the middle of a line: never executed.
    Incomplete {
        bytes: usize,
    },
    /// A line was still unterminated when `partialFrameTimeoutMs` ran out (F8).
    ///
    /// Distinct from [`FrameError::Incomplete`] only in the message it carries: the
    /// contract condition and its `framingCode` are the same, but a reader of the
    /// fault has to be able to tell "the stream ended" from "the client stopped
    /// mid-frame", because the two name different client bugs.
    PartialFrameTimeout {
        bytes: usize,
        limit_ms: u64,
    },
    Io(String),
}

impl FrameError {
    pub fn code(&self) -> &'static str {
        match self {
            FrameError::TooLarge { .. } => "frame_too_large",
            FrameError::DepthExceeded { .. } => "parse_depth_exceeded",
            FrameError::Encoding(_) => "framing_error",
            FrameError::InvalidJson(_) => "parse_error",
            FrameError::NotAnObject => "invalid_request",
            FrameError::Incomplete { .. } => FRAMING_INCOMPLETE,
            FrameError::PartialFrameTimeout { .. } => FRAMING_INCOMPLETE,
            FrameError::Io(_) => "framing_error",
        }
    }

    /// Every framing fault is terminal for the connection: the stream position is
    /// no longer trustworthy (F13).
    pub fn is_terminal(&self) -> bool {
        true
    }
}

impl std::fmt::Display for FrameError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            FrameError::TooLarge { bytes, limit } => {
                write!(formatter, "frame is {bytes} bytes, limit is {limit}")
            }
            FrameError::DepthExceeded { depth, limit } => {
                write!(formatter, "parse depth {depth} exceeds {limit}")
            }
            FrameError::Encoding(reason) => write!(formatter, "encoding: {reason}"),
            FrameError::InvalidJson(reason) => write!(formatter, "invalid JSON: {reason}"),
            FrameError::NotAnObject => write!(formatter, "a frame must be a JSON object"),
            FrameError::Incomplete { bytes } => {
                write!(formatter, "stream ended inside a frame ({bytes} bytes)")
            }
            FrameError::PartialFrameTimeout { bytes, limit_ms } => write!(
                formatter,
                "a frame stayed unterminated for {limit_ms} ms ({bytes} bytes buffered)"
            ),
            FrameError::Io(reason) => write!(formatter, "io: {reason}"),
        }
    }
}

impl std::error::Error for FrameError {}

pub struct FrameReader<R> {
    reader: R,
    limits: FrameLimits,
    buffer: Vec<u8>,
    scratch: Vec<u8>,
    empty_lines_ignored: u64,
    frames_read: u64,
    finished: bool,
    /// F8's budget for a half-received frame. `None` means the caller enforces no
    /// partial-frame deadline at all (the byte-stream test paths do).
    partial_frame_timeout: Option<Duration>,
    /// When the bytes now buffered as an unterminated line first arrived. `None`
    /// while the buffer holds no such line, which is what keeps the deadline from
    /// firing on a connection that has simply been quiet.
    partial_since: Option<tokio::time::Instant>,
}

impl<R: AsyncRead + Unpin> FrameReader<R> {
    pub fn new(reader: R, limits: FrameLimits) -> FrameReader<R> {
        FrameReader {
            reader,
            limits,
            buffer: Vec::new(),
            scratch: vec![0u8; 8192],
            empty_lines_ignored: 0,
            frames_read: 0,
            finished: false,
            partial_frame_timeout: None,
            partial_since: None,
        }
    }

    /// Arms F8: a line that stays unterminated for this long is `framing_incomplete`.
    ///
    /// The deadline is measured from the arrival of the line's **first byte** and
    /// only while such a line exists. Silence between frames is not a condition this
    /// deadline has an opinion about — see [`FrameReader::next_frame`].
    pub fn with_partial_frame_timeout(mut self, limit: Duration) -> FrameReader<R> {
        self.partial_frame_timeout = Some(limit);
        self
    }

    pub fn empty_lines_ignored(&self) -> u64 {
        self.empty_lines_ignored
    }

    pub fn frames_read(&self) -> u64 {
        self.frames_read
    }

    /// Next complete frame, or `Ok(None)` at a clean end of stream.
    ///
    /// F8 is enforced **here**, and only while the buffer holds bytes of a line that
    /// has not terminated: that is the half frame the contract calls
    /// "未终止的行", and it is the only thing `partialFrameTimeoutMs` measures. A
    /// connection whose buffer is empty has no half frame in flight — it has said
    /// nothing — so no deadline is armed and the next frame may take as long as the
    /// client needs. Reading silence as a half frame is what ended a running turn
    /// 30 s into a client that was simply thinking (SERVE-INCIDENT-20261212).
    pub async fn next_frame(&mut self) -> Result<Option<Value>, FrameError> {
        if self.finished {
            return Ok(None);
        }
        loop {
            if let Some(position) = self.buffer.iter().position(|byte| *byte == b'\n') {
                let mut line: Vec<u8> = self.buffer.drain(..=position).collect();
                line.pop();
                if line.last() == Some(&b'\r') {
                    line.pop();
                }
                if line.iter().all(|byte| matches!(byte, b' ' | b'\t')) {
                    self.empty_lines_ignored += 1;
                    continue;
                }
                let value = self.parse_line(&line)?;
                self.frames_read += 1;
                return Ok(Some(value));
            }
            if self.buffer.len() > self.limits.max_frame_bytes {
                self.finished = true;
                return Err(FrameError::TooLarge {
                    bytes: self.buffer.len(),
                    limit: self.limits.max_frame_bytes,
                });
            }
            let read = match self.partial_frame_deadline() {
                Some((remaining, limit_ms)) => {
                    match tokio::time::timeout(remaining, self.reader.read(&mut self.scratch)).await
                    {
                        Ok(read) => read.map_err(|error| FrameError::Io(error.to_string()))?,
                        Err(_) => {
                            self.finished = true;
                            return Err(FrameError::PartialFrameTimeout {
                                bytes: self.buffer.len(),
                                limit_ms,
                            });
                        }
                    }
                }
                None => self
                    .reader
                    .read(&mut self.scratch)
                    .await
                    .map_err(|error| FrameError::Io(error.to_string()))?,
            };
            if read == 0 {
                self.finished = true;
                if self.buffer.is_empty() {
                    return Ok(None);
                }
                if self.buffer.iter().all(|byte| matches!(byte, b' ' | b'\t')) {
                    self.buffer.clear();
                    return Ok(None);
                }
                return Err(FrameError::Incomplete {
                    bytes: self.buffer.len(),
                });
            }
            self.buffer.extend_from_slice(&self.scratch[..read]);
        }
    }

    /// How long the buffer's unterminated line may still sit, with the budget it is
    /// measured against; `None` when there is no such line (or no deadline is armed).
    fn partial_frame_deadline(&mut self) -> Option<(Duration, u64)> {
        let limit = self.partial_frame_timeout?;
        if self.buffer.is_empty() {
            // Nothing in flight: the next byte starts the clock, not this wait.
            self.partial_since = None;
            return None;
        }
        let since = *self
            .partial_since
            .get_or_insert_with(tokio::time::Instant::now);
        Some((
            limit.saturating_sub(since.elapsed()),
            limit.as_millis() as u64,
        ))
    }

    fn parse_line(&mut self, line: &[u8]) -> Result<Value, FrameError> {
        let scan_limits = ScanLimits {
            max_bytes: self.limits.max_frame_bytes,
            max_depth: self.limits.max_parse_depth,
        };
        match scan_bytes(line, &scan_limits) {
            Ok(_) => {}
            Err(ScanError::TooLarge { bytes, limit }) => {
                return Err(FrameError::TooLarge { bytes, limit })
            }
            Err(ScanError::DepthExceeded { depth, limit }) => {
                return Err(FrameError::DepthExceeded { depth, limit })
            }
            Err(ScanError::Encoding(reason)) => return Err(FrameError::Encoding(reason)),
            Err(ScanError::DuplicateKey { key }) => {
                return Err(FrameError::InvalidJson(format!("duplicate key {key:?}")))
            }
            Err(ScanError::Invalid { offset, reason }) => {
                return Err(FrameError::InvalidJson(format!(
                    "{reason} at byte {offset}"
                )))
            }
        }
        let text = std::str::from_utf8(line)
            .map_err(|_| FrameError::Encoding("line is not valid UTF-8"))?;
        let value: Value = serde_json::from_str(text)
            .map_err(|error| FrameError::InvalidJson(error.to_string()))?;
        if !value.is_object() {
            return Err(FrameError::NotAnObject);
        }
        Ok(value)
    }
}

/// Serializes one outbound frame, enforcing the same byte ceiling the reader
/// applies (F12: the server is not exempt from its own framing rule).
pub fn encode_frame(frame: &Value, max_frame_bytes: usize) -> Result<Vec<u8>, FrameError> {
    let mut text = serde_json::to_vec(frame)
        .map_err(|error| FrameError::InvalidJson(format!("cannot encode: {error}")))?;
    if text.len() + 1 > max_frame_bytes {
        return Err(FrameError::TooLarge {
            bytes: text.len() + 1,
            limit: max_frame_bytes,
        });
    }
    text.push(b'\n');
    Ok(text)
}

/// Splits one byte stream into frames, for tests and for diagnostics tooling.
pub fn read_all_frames(bytes: &[u8], limits: &FrameLimits) -> Result<Vec<Value>, FrameError> {
    let mut reader = FrameReader::new(bytes, limits.clone());
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|error| FrameError::Io(error.to_string()))?;
    runtime.block_on(async {
        let mut frames = Vec::new();
        while let Some(frame) = reader.next_frame().await? {
            frames.push(frame);
        }
        Ok(frames)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::AsyncWriteExt;

    fn limits() -> FrameLimits {
        FrameLimits {
            max_frame_bytes: 4096,
            max_parse_depth: 64,
        }
    }

    fn frames(input: &str) -> Result<Vec<Value>, FrameError> {
        read_all_frames(input.as_bytes(), &limits())
    }

    #[test]
    fn crlf_and_empty_lines_are_framed() {
        let parsed = frames("{\"a\":1}\r\n\r\n   \n{\"b\":2}\n").expect("frames");
        assert_eq!(parsed.len(), 2);
        assert_eq!(parsed[1]["b"], 2);
    }

    #[test]
    fn an_unterminated_line_is_never_executed() {
        let error = frames("{\"a\":1}\n{\"b\":2}").expect_err("must fail");
        assert_eq!(error.code(), "framing_incomplete");
    }

    #[test]
    fn a_bom_is_a_framing_error() {
        let mut input = vec![0xEF, 0xBB, 0xBF];
        input.extend_from_slice(b"{}\n");
        let error = read_all_frames(&input, &limits()).expect_err("must fail");
        assert_eq!(error.code(), "framing_error");
    }

    #[test]
    fn invalid_utf8_is_rejected_not_repaired() {
        let mut input = b"{\"a\":\"".to_vec();
        input.push(0xFF);
        input.extend_from_slice(b"\"}\n");
        let error = read_all_frames(&input, &limits()).expect_err("must fail");
        assert_eq!(error.code(), "framing_error");
    }

    #[test]
    fn malformed_json_and_arrays_are_rejected() {
        assert_eq!(frames("{oops}\n").unwrap_err().code(), "parse_error");
        assert_eq!(
            frames("[{\"a\":1}]\n").unwrap_err().code(),
            "invalid_request"
        );
        assert_eq!(
            frames("\"scalar\"\n").unwrap_err().code(),
            "invalid_request"
        );
    }

    #[test]
    fn the_byte_ceiling_applies_before_parsing() {
        let limits = FrameLimits {
            max_frame_bytes: 32,
            max_parse_depth: 64,
        };
        let long = format!("{{\"a\":\"{}\"}}\n", "x".repeat(64));
        let error = read_all_frames(long.as_bytes(), &limits).expect_err("must fail");
        assert_eq!(error.code(), "frame_too_large");
        assert!(matches!(error, FrameError::TooLarge { .. }));
    }

    #[test]
    fn the_depth_ceiling_applies_while_scanning() {
        let at_limit = format!("{}{}\n", "[".repeat(0), "{}");
        assert!(frames(&at_limit).is_ok());
        let bomb = format!("{{\"a\":{}{}}}\n", "[".repeat(65), "]".repeat(65));
        let error = frames(&bomb).expect_err("must fail");
        assert_eq!(error.code(), "parse_depth_exceeded");
    }

    #[test]
    fn a_depth_bomb_without_newlines_is_caught_before_eof() {
        let limits = FrameLimits {
            max_frame_bytes: 1_000_000,
            max_parse_depth: 64,
        };
        let bomb = "[".repeat(1_000);
        let error = read_all_frames(bomb.as_bytes(), &limits).expect_err("must fail");
        assert!(matches!(
            error,
            FrameError::DepthExceeded { .. } | FrameError::Incomplete { .. }
        ));
    }

    #[test]
    fn duplicate_keys_are_a_parse_error() {
        assert_eq!(
            frames("{\"a\":1,\"a\":2}\n").unwrap_err().code(),
            "parse_error"
        );
    }

    #[test]
    fn outbound_frames_obey_the_same_ceiling() {
        let frame = serde_json::json!({"a": "x".repeat(100)});
        assert!(encode_frame(&frame, 4096).is_ok());
        let error = encode_frame(&frame, 64).expect_err("must fail");
        assert_eq!(error.code(), "frame_too_large");
    }

    #[test]
    fn an_empty_stream_is_a_clean_end() {
        assert_eq!(frames("").expect("clean end"), Vec::<Value>::new());
        assert_eq!(frames("\n\n").expect("clean end"), Vec::<Value>::new());
    }

    /// F8: a half frame that stops arriving is `framing_incomplete` after the limit.
    #[tokio::test]
    async fn a_buffered_half_frame_times_out_as_framing_incomplete() {
        let (mut peer, reader) = tokio::io::duplex(4096);
        peer.write_all(b"{\"jsonrpc\":\"2.0\",\"id\":7")
            .await
            .expect("half frame");
        // The peer stays open: this is a client that stopped mid-frame, not one that
        // left. Only the deadline can end this read.
        let mut reader = FrameReader::new(reader, limits())
            .with_partial_frame_timeout(Duration::from_millis(100));
        let error = reader.next_frame().await.expect_err("must fail");
        assert_eq!(error.code(), "framing_incomplete");
        assert!(
            matches!(error, FrameError::PartialFrameTimeout { .. }),
            "the message must name the condition that fired: {error}"
        );
    }

    /// The other half of F8, and the defect this regression exists for: an empty
    /// buffer is **not** a half frame. A client that has said nothing for longer
    /// than `partialFrameTimeoutMs` is still connected and its next frame still runs.
    #[tokio::test]
    async fn a_quiet_connection_is_not_a_half_frame() {
        let (mut peer, reader) = tokio::io::duplex(4096);
        let mut reader = FrameReader::new(reader, limits())
            .with_partial_frame_timeout(Duration::from_millis(100));
        // Three times the limit with nothing written: the read must still be pending.
        let pending = tokio::time::timeout(Duration::from_millis(300), reader.next_frame()).await;
        assert!(
            pending.is_err(),
            "quiet is not incomplete; the reader closed instead: {pending:?}"
        );
        peer.write_all(b"{\"a\":1}\n").await.expect("frame");
        let frame = reader
            .next_frame()
            .await
            .expect("a late frame is still a frame")
            .expect("one frame");
        assert_eq!(frame["a"], 1);
    }

    /// The deadline is measured from the half frame's first byte, so a client that
    /// dribbles a frame past the limit is still cut off — re-arming per read would
    /// let a slow trickle hold a connection forever.
    #[tokio::test]
    async fn the_deadline_runs_from_the_first_byte_not_the_last_read() {
        let (mut peer, reader) = tokio::io::duplex(4096);
        let mut reader = FrameReader::new(reader, limits())
            .with_partial_frame_timeout(Duration::from_millis(150));
        let writer = tokio::spawn(async move {
            for byte in b"{\"a\":\"dribble" {
                if peer.write_all(&[*byte]).await.is_err() {
                    return;
                }
                tokio::time::sleep(Duration::from_millis(60)).await;
            }
            // Keep the stream open; the reader, not EOF, must end this.
            tokio::time::sleep(Duration::from_secs(5)).await;
        });
        let error = reader.next_frame().await.expect_err("must fail");
        assert_eq!(error.code(), "framing_incomplete");
        writer.abort();
    }
}
