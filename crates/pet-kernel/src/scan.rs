//! A structural JSON scan that runs *before* any value is allocated.
//!
//! The contract needs three properties that a "parse, then inspect" approach
//! cannot give: the byte ceiling is enforced before parsing (ipc F4), the depth
//! ceiling is enforced while scanning (F5), and duplicate object keys are
//! rejected rather than silently collapsed by the last-wins parser (identity
//! §2 rule 4). `serde_json` still does the real parse afterwards; this scan only
//! decides whether that parse is allowed to happen.

use std::collections::BTreeSet;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ScanLimits {
    pub max_bytes: usize,
    pub max_depth: usize,
}

impl Default for ScanLimits {
    fn default() -> Self {
        ScanLimits {
            max_bytes: 16 * 1024 * 1024,
            max_depth: 64,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ScanError {
    /// Input is not UTF-8, or carries a BOM where the contract forbids one.
    Encoding(&'static str),
    /// Byte ceiling hit before the scan completed.
    TooLarge { bytes: usize, limit: usize },
    /// Nesting deeper than the ceiling; reported before the subtree exists.
    DepthExceeded { depth: usize, limit: usize },
    /// Two identical keys in one object.
    DuplicateKey { key: String },
    /// Malformed JSON. `offset` points at the byte that stopped the scan.
    Invalid { offset: usize, reason: &'static str },
}

impl std::fmt::Display for ScanError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ScanError::Encoding(reason) => write!(formatter, "encoding: {reason}"),
            ScanError::TooLarge { bytes, limit } => {
                write!(formatter, "frame is {bytes} bytes, limit is {limit}")
            }
            ScanError::DepthExceeded { depth, limit } => {
                write!(formatter, "nesting depth {depth} exceeds limit {limit}")
            }
            ScanError::DuplicateKey { key } => write!(formatter, "duplicate object key {key:?}"),
            ScanError::Invalid { offset, reason } => {
                write!(formatter, "invalid JSON at byte {offset}: {reason}")
            }
        }
    }
}

impl std::error::Error for ScanError {}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ScanReport {
    pub bytes: usize,
    pub max_depth_seen: usize,
}

/// Scans one JSON text. The caller is responsible for turning bytes into `&str`
/// first when the encoding error needs to be distinguished from a size error;
/// `scan_bytes` does both in contract order (size, then UTF-8, then structure).
pub fn scan_bytes(bytes: &[u8], limits: &ScanLimits) -> Result<ScanReport, ScanError> {
    if bytes.len() > limits.max_bytes {
        return Err(ScanError::TooLarge {
            bytes: bytes.len(),
            limit: limits.max_bytes,
        });
    }
    if bytes.starts_with(&[0xEF, 0xBB, 0xBF]) {
        return Err(ScanError::Encoding("UTF-8 BOM is not accepted"));
    }
    let text =
        std::str::from_utf8(bytes).map_err(|_| ScanError::Encoding("input is not valid UTF-8"))?;
    scan_str(text, limits)
}

pub fn scan_str(text: &str, limits: &ScanLimits) -> Result<ScanReport, ScanError> {
    let bytes = text.as_bytes();
    if bytes.len() > limits.max_bytes {
        return Err(ScanError::TooLarge {
            bytes: bytes.len(),
            limit: limits.max_bytes,
        });
    }
    if bytes.starts_with(&[0xEF, 0xBB, 0xBF]) {
        return Err(ScanError::Encoding("UTF-8 BOM is not accepted"));
    }
    let mut scanner = Scanner {
        bytes,
        index: 0,
        limits,
        max_depth_seen: 0,
    };
    scanner.skip_whitespace();
    scanner.scan_value(1)?;
    scanner.skip_whitespace();
    if scanner.index != bytes.len() {
        return Err(ScanError::Invalid {
            offset: scanner.index,
            reason: "trailing content after the JSON value",
        });
    }
    Ok(ScanReport {
        bytes: bytes.len(),
        max_depth_seen: scanner.max_depth_seen,
    })
}

struct Scanner<'a> {
    bytes: &'a [u8],
    index: usize,
    limits: &'a ScanLimits,
    max_depth_seen: usize,
}

impl<'a> Scanner<'a> {
    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.index).copied()
    }

    fn invalid(&self, reason: &'static str) -> ScanError {
        ScanError::Invalid {
            offset: self.index,
            reason,
        }
    }

    fn skip_whitespace(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.index += 1;
        }
    }

    fn scan_value(&mut self, depth: usize) -> Result<(), ScanError> {
        if depth > self.limits.max_depth {
            return Err(ScanError::DepthExceeded {
                depth,
                limit: self.limits.max_depth,
            });
        }
        self.max_depth_seen = self.max_depth_seen.max(depth);
        match self.peek() {
            None => Err(self.invalid("unexpected end of input")),
            Some(b'{') => self.scan_object(depth),
            Some(b'[') => self.scan_array(depth),
            Some(b'"') => {
                self.scan_string()?;
                Ok(())
            }
            Some(b't') => self.scan_literal("true"),
            Some(b'f') => self.scan_literal("false"),
            Some(b'n') => self.scan_literal("null"),
            Some(byte) if byte == b'-' || byte.is_ascii_digit() => self.scan_number(),
            Some(_) => Err(self.invalid("unexpected character")),
        }
    }

    fn scan_literal(&mut self, literal: &str) -> Result<(), ScanError> {
        if self.bytes[self.index..].starts_with(literal.as_bytes()) {
            self.index += literal.len();
            Ok(())
        } else {
            Err(self.invalid("unknown literal"))
        }
    }

    fn scan_number(&mut self) -> Result<(), ScanError> {
        let start = self.index;
        if self.peek() == Some(b'-') {
            self.index += 1;
        }
        let mut digits = 0;
        let leading_zero = self.peek() == Some(b'0');
        while matches!(self.peek(), Some(byte) if byte.is_ascii_digit()) {
            self.index += 1;
            digits += 1;
        }
        if digits == 0 {
            return Err(self.invalid("number needs at least one digit"));
        }
        if leading_zero && digits > 1 {
            return Err(self.invalid("leading zero in number"));
        }
        if self.peek() == Some(b'.') {
            self.index += 1;
            let mut fraction = 0;
            while matches!(self.peek(), Some(byte) if byte.is_ascii_digit()) {
                self.index += 1;
                fraction += 1;
            }
            if fraction == 0 {
                return Err(self.invalid("fraction needs at least one digit"));
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            self.index += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.index += 1;
            }
            let mut exponent = 0;
            while matches!(self.peek(), Some(byte) if byte.is_ascii_digit()) {
                self.index += 1;
                exponent += 1;
            }
            if exponent == 0 {
                return Err(self.invalid("exponent needs at least one digit"));
            }
        }
        if self.index == start {
            return Err(self.invalid("empty number"));
        }
        Ok(())
    }

    fn scan_string(&mut self) -> Result<String, ScanError> {
        if self.peek() != Some(b'"') {
            return Err(self.invalid("expected a string"));
        }
        self.index += 1;
        let mut out = String::new();
        loop {
            match self.peek() {
                None => return Err(self.invalid("unterminated string")),
                Some(b'"') => {
                    self.index += 1;
                    return Ok(out);
                }
                Some(b'\\') => {
                    self.index += 1;
                    let Some(escape) = self.peek() else {
                        return Err(self.invalid("unterminated escape"));
                    };
                    self.index += 1;
                    match escape {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{8}'),
                        b'f' => out.push('\u{c}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let code = self.scan_hex4()?;
                            if (0xD800..0xDC00).contains(&code) {
                                // Surrogate pair: the low half must follow.
                                if self.peek() != Some(b'\\')
                                    || self.bytes.get(self.index + 1) != Some(&b'u')
                                {
                                    return Err(self.invalid("lone high surrogate"));
                                }
                                self.index += 2;
                                let low = self.scan_hex4()?;
                                if !(0xDC00..0xE000).contains(&low) {
                                    return Err(self.invalid("invalid surrogate pair"));
                                }
                                let combined = 0x1_0000 + ((code - 0xD800) << 10) + (low - 0xDC00);
                                out.push(
                                    char::from_u32(combined).ok_or_else(|| {
                                        self.invalid("surrogate pair out of range")
                                    })?,
                                );
                            } else if (0xDC00..0xE000).contains(&code) {
                                return Err(self.invalid("lone low surrogate"));
                            } else {
                                out.push(
                                    char::from_u32(code)
                                        .ok_or_else(|| self.invalid("escape out of range"))?,
                                );
                            }
                        }
                        _ => return Err(self.invalid("unknown escape")),
                    }
                }
                Some(byte) if byte < 0x20 => {
                    return Err(self.invalid("unescaped control character in string"))
                }
                Some(byte) => {
                    // The whole input was validated as UTF-8 up front, so the sequence
                    // length comes from the lead byte. Re-validating the remainder for
                    // every character made one long string cost the square of its length
                    // (an 828 KiB frame took 13 s of CPU).
                    let width = match byte {
                        0x00..=0x7F => 1,
                        0xC0..=0xDF => 2,
                        0xE0..=0xEF => 3,
                        0xF0..=0xF7 => 4,
                        _ => return Err(self.invalid("invalid UTF-8 inside string")),
                    };
                    let Some(sequence) = self.bytes.get(self.index..self.index + width) else {
                        return Err(self.invalid("invalid UTF-8 inside string"));
                    };
                    let Some(ch) = std::str::from_utf8(sequence)
                        .ok()
                        .and_then(|text| text.chars().next())
                    else {
                        return Err(self.invalid("invalid UTF-8 inside string"));
                    };
                    out.push(ch);
                    self.index += width;
                }
            }
        }
    }

    fn scan_hex4(&mut self) -> Result<u32, ScanError> {
        let mut value = 0u32;
        for _ in 0..4 {
            let Some(byte) = self.peek() else {
                return Err(self.invalid("truncated \\u escape"));
            };
            let digit = match byte {
                b'0'..=b'9' => byte - b'0',
                b'a'..=b'f' => byte - b'a' + 10,
                b'A'..=b'F' => byte - b'A' + 10,
                _ => return Err(self.invalid("non-hex digit in \\u escape")),
            };
            value = value * 16 + digit as u32;
            self.index += 1;
        }
        Ok(value)
    }

    fn scan_object(&mut self, depth: usize) -> Result<(), ScanError> {
        self.index += 1;
        let mut keys: BTreeSet<String> = BTreeSet::new();
        self.skip_whitespace();
        if self.peek() == Some(b'}') {
            self.index += 1;
            return Ok(());
        }
        loop {
            self.skip_whitespace();
            let key = self.scan_string()?;
            if !keys.insert(key.clone()) {
                return Err(ScanError::DuplicateKey { key });
            }
            self.skip_whitespace();
            if self.peek() != Some(b':') {
                return Err(self.invalid("expected ':' after object key"));
            }
            self.index += 1;
            self.skip_whitespace();
            self.scan_value(depth + 1)?;
            self.skip_whitespace();
            match self.peek() {
                Some(b',') => {
                    self.index += 1;
                }
                Some(b'}') => {
                    self.index += 1;
                    return Ok(());
                }
                _ => return Err(self.invalid("expected ',' or '}' in object")),
            }
        }
    }

    fn scan_array(&mut self, depth: usize) -> Result<(), ScanError> {
        self.index += 1;
        self.skip_whitespace();
        if self.peek() == Some(b']') {
            self.index += 1;
            return Ok(());
        }
        loop {
            self.skip_whitespace();
            self.scan_value(depth + 1)?;
            self.skip_whitespace();
            match self.peek() {
                Some(b',') => {
                    self.index += 1;
                }
                Some(b']') => {
                    self.index += 1;
                    return Ok(());
                }
                _ => return Err(self.invalid("expected ',' or ']' in array")),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scan(text: &str) -> Result<ScanReport, ScanError> {
        scan_str(text, &ScanLimits::default())
    }

    #[test]
    fn accepts_the_shapes_the_protocol_uses() {
        assert!(scan(r#"{"jsonrpc":"2.0","id":1,"method":"ping","params":{}}"#).is_ok());
        assert!(scan(r#"["a",1,true,null,1.5e3]"#).is_ok());
        assert!(scan(r#""\ud83d\ude00""#).is_ok());
    }

    #[test]
    fn rejects_duplicate_keys_instead_of_last_wins() {
        assert_eq!(
            scan(r#"{"a":1,"a":2}"#),
            Err(ScanError::DuplicateKey { key: "a".into() })
        );
        assert!(
            scan(r#"[{"a":1},{"a":2}]"#).is_ok(),
            "different objects may repeat a key"
        );
    }

    #[test]
    fn depth_ceiling_is_enforced_at_the_limit() {
        let at_limit = format!("{}{}", "[".repeat(64), "]".repeat(64));
        let over_limit = format!("{}{}", "[".repeat(65), "]".repeat(65));
        let limits = ScanLimits {
            max_depth: 64,
            ..ScanLimits::default()
        };
        assert!(scan_str(&at_limit, &limits).is_ok());
        assert_eq!(
            scan_str(&over_limit, &limits),
            Err(ScanError::DepthExceeded {
                depth: 65,
                limit: 64
            })
        );
    }

    #[test]
    fn deep_input_without_newlines_is_caught_before_parsing() {
        let bomb = "[".repeat(10_000);
        let limits = ScanLimits::default();
        assert!(matches!(
            scan_str(&bomb, &limits),
            Err(ScanError::DepthExceeded { .. })
        ));
    }

    #[test]
    fn byte_ceiling_is_enforced_before_structure() {
        let limits = ScanLimits {
            max_bytes: 8,
            max_depth: 64,
        };
        assert_eq!(
            scan_str("{\"aaaaaaaaaa\":1}", &limits),
            Err(ScanError::TooLarge {
                bytes: 16,
                limit: 8
            })
        );
    }

    #[test]
    fn bom_and_invalid_utf8_are_framing_errors() {
        assert!(matches!(
            scan_bytes(b"\xEF\xBB\xBF{}", &ScanLimits::default()),
            Err(ScanError::Encoding(_))
        ));
        assert!(matches!(
            scan_bytes(b"{\"a\":\"\xFF\"}", &ScanLimits::default()),
            Err(ScanError::Encoding(_))
        ));
    }

    #[test]
    fn malformed_json_is_rejected() {
        for text in ["{", "{\"a\" 1}", "[1,]", "nul", "01", "\"tab\tinside\""] {
            assert!(scan(text).is_err(), "{text:?} must be rejected");
        }
    }

    #[test]
    fn trailing_content_is_rejected() {
        assert!(scan("{} {}").is_err());
        assert!(scan("{}x").is_err());
    }
}
