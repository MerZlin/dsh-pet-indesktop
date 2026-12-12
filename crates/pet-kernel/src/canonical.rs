//! Canonical JSON `g1-cjson-v1` and payload digests (G1-1 §2).
//!
//! Rules implemented here, in the order the contract states them: sorted object
//! keys, no insignificant whitespace, shortest decimal numbers with `-0` folded
//! to `0` and integer-valued floats folded to integers, `null` distinct from a
//! missing field, and rejection (never silent rounding) of numbers or strings
//! that cannot be represented exactly. Duplicate keys are rejected by the
//! structural scan in [`crate::scan`], which runs first.

use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::scan::{scan_str, ScanError, ScanLimits};

pub const CANONICALIZATION_VERSION: &str = "g1-cjson-v1";
pub const DIGEST_PREFIX: &str = "sha256:";

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum CanonicalError {
    NotJson(String),
    Scan(ScanError),
    NumberOutOfRange(String),
    Unsupported(String),
}

impl std::fmt::Display for CanonicalError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            CanonicalError::NotJson(message) => write!(formatter, "invalid JSON: {message}"),
            CanonicalError::Scan(error) => write!(formatter, "invalid JSON: {error}"),
            CanonicalError::NumberOutOfRange(text) => {
                write!(formatter, "number cannot be represented exactly: {text}")
            }
            CanonicalError::Unsupported(what) => write!(formatter, "unsupported value: {what}"),
        }
    }
}

impl std::error::Error for CanonicalError {}

/// Canonical bytes for a JSON *text*: the text is scanned (duplicate keys, depth,
/// encoding) before it is parsed, so a document that would be collapsed by the
/// parser never reaches the canonicalizer.
pub fn canonicalize_text(text: &str) -> Result<String, CanonicalError> {
    scan_str(text, &ScanLimits::default()).map_err(CanonicalError::Scan)?;
    let value: Value =
        serde_json::from_str(text).map_err(|error| CanonicalError::NotJson(error.to_string()))?;
    canonicalize(&value)
}

pub fn canonicalize(value: &Value) -> Result<String, CanonicalError> {
    let mut out = String::new();
    write_value(value, &mut out)?;
    Ok(out)
}

fn write_value(value: &Value, out: &mut String) -> Result<(), CanonicalError> {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Number(number) => out.push_str(&canonical_number(number)?),
        Value::String(text) => {
            let escaped = serde_json::to_string(text)
                .map_err(|error| CanonicalError::Unsupported(error.to_string()))?;
            out.push_str(&escaped);
        }
        Value::Array(items) => {
            out.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                write_value(item, out)?;
            }
            out.push(']');
        }
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            // UTF-8 byte order equals Unicode code point order, which is what
            // the contract asks for; sorting by bytes is not an approximation.
            keys.sort_unstable();
            out.push('{');
            for (index, key) in keys.into_iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                let escaped = serde_json::to_string(key)
                    .map_err(|error| CanonicalError::Unsupported(error.to_string()))?;
                out.push_str(&escaped);
                out.push(':');
                write_value(&map[key], out)?;
            }
            out.push('}');
        }
    }
    Ok(())
}

fn canonical_number(number: &serde_json::Number) -> Result<String, CanonicalError> {
    if let Some(int) = number.as_i64() {
        return Ok(int.to_string());
    }
    if let Some(uint) = number.as_u64() {
        return Ok(uint.to_string());
    }
    let Some(float) = number.as_f64() else {
        return Err(CanonicalError::NumberOutOfRange(number.to_string()));
    };
    if !float.is_finite() {
        return Err(CanonicalError::NumberOutOfRange(number.to_string()));
    }
    if float == 0.0 {
        return Ok("0".to_string());
    }
    if float.fract() == 0.0 {
        if float >= i64::MIN as f64 && float <= i64::MAX as f64 {
            return Ok((float as i64).to_string());
        }
        return Err(CanonicalError::NumberOutOfRange(number.to_string()));
    }
    // The spelling must be the *writer's* spelling: `serde_json` formats floats with ryu,
    // and std's `{}` can pick a different spelling of the same double (for a subnormal,
    // a long decimal expansion vs. `2.225073858507201e-308`). Two spellings mean two
    // digests, and the store then calls its own rows corrupt. `Number::to_string()` is
    // ryu's shortest round-trip form, so canonicalisation is stable by construction.
    let text = number.to_string();
    // Re-parse to prove the shortest representation round-trips exactly; if it
    // does not, the value has no exact decimal form and must be rejected.
    let reparsed: f64 = text
        .parse()
        .map_err(|_| CanonicalError::NumberOutOfRange(number.to_string()))?;
    if reparsed.to_bits() != float.to_bits() {
        return Err(CanonicalError::NumberOutOfRange(number.to_string()));
    }
    Ok(text)
}

pub fn sha256_hex(bytes: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(bytes);
    hex(&hasher.finalize())
}

pub fn sha256_digest(bytes: &[u8]) -> String {
    format!("{DIGEST_PREFIX}{}", sha256_hex(bytes))
}

/// `sha256:` + lowercase hex of the canonical bytes.
pub fn payload_digest(value: &Value) -> Result<String, CanonicalError> {
    let canonical = canonicalize(value)?;
    Ok(sha256_digest(canonical.as_bytes()))
}

pub fn payload_digest_text(payload_text: &str) -> Result<String, CanonicalError> {
    let canonical = canonicalize_text(payload_text)?;
    Ok(sha256_digest(canonical.as_bytes()))
}

fn hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push(DIGITS[(byte >> 4) as usize] as char);
        out.push(DIGITS[(byte & 0x0f) as usize] as char);
    }
    out
}

/// Validates the `sha256:<64 lowercase hex>` shape used across the contracts.
pub fn is_digest(value: &str) -> bool {
    let Some(rest) = value.strip_prefix(DIGEST_PREFIX) else {
        return false;
    };
    rest.len() == 64
        && rest
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn value(text: &str) -> Value {
        serde_json::from_str(text).expect("test JSON")
    }

    #[test]
    fn keys_are_sorted_and_separators_are_compact() {
        let canonical = canonicalize(&value(r#"{"b":1,"a":{"d":2,"c":3}}"#)).unwrap();
        assert_eq!(canonical, r#"{"a":{"c":3,"d":2},"b":1}"#);
    }

    #[test]
    fn integers_and_equal_decimals_canonicalize_identically() {
        assert_eq!(canonicalize(&value("1")).unwrap(), "1");
        assert_eq!(canonicalize(&value("1.0")).unwrap(), "1");
        assert_eq!(canonicalize(&value("1e0")).unwrap(), "1");
        assert_eq!(canonicalize(&value("-0")).unwrap(), "0");
        assert_eq!(canonicalize(&value("-0.0")).unwrap(), "0");
        assert_eq!(canonicalize(&value("1.5")).unwrap(), "1.5");
    }

    #[test]
    fn null_is_not_a_missing_field() {
        assert_ne!(
            canonicalize(&value(r#"{"a":null}"#)).unwrap(),
            canonicalize(&value(r#"{}"#)).unwrap()
        );
    }

    #[test]
    fn arrays_keep_their_order() {
        assert_eq!(canonicalize(&value(r#"[3,1,2]"#)).unwrap(), "[3,1,2]");
    }

    #[test]
    fn unicode_and_whitespace_are_preserved_verbatim() {
        let canonical = canonicalize(&value(r#"{"k":"a b\u00e9"}"#)).unwrap();
        assert_eq!(canonical, "{\"k\":\"a bé\"}");
        assert_ne!(
            canonicalize(&value(r#"{"k":" a"}"#)).unwrap(),
            canonicalize(&value(r#"{"k":"a"}"#)).unwrap()
        );
    }

    #[test]
    fn duplicate_keys_are_rejected_before_parsing() {
        assert!(matches!(
            canonicalize_text(r#"{"a":1,"a":2}"#),
            Err(CanonicalError::Scan(_))
        ));
    }

    #[test]
    fn digest_is_stable_across_key_order() {
        let first = payload_digest(&value(r#"{"a":1,"b":2}"#)).unwrap();
        let second = payload_digest(&value(r#"{"b":2,"a":1}"#)).unwrap();
        assert_eq!(first, second);
        assert!(is_digest(&first), "{first}");
        assert_eq!(first.len(), 71);
    }

    #[test]
    fn digest_matches_a_known_vector() {
        // sha256("{}") — an independent constant, so a broken hex encoder fails.
        assert_eq!(
            payload_digest(&value("{}")).unwrap(),
            "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
        );
    }

    #[test]
    fn integer_valued_floats_outside_i64_are_rejected_not_rounded() {
        // 1e30 is integer-valued but has no exact integer form here; silently
        // printing a rounded integer would change the payload's meaning.
        let huge = value("1e30");
        assert!(matches!(
            canonicalize(&huge),
            Err(CanonicalError::NumberOutOfRange(_))
        ));
    }

    #[test]
    fn canonicalisation_is_stable_under_write_then_read() {
        // Measured, not theoretical: without serde_json's `float_roundtrip` feature the
        // fast parser read `0.9729828738895503` back as the neighbouring double, so
        // re-canonicalising a row the store had just written produced `...504` and the
        // digest check declared that row corrupt (`evidence/45/d1-coding/runs/d1c-s1b`,
        // `doctor` → `mid_log_row corruption` on sequence 147).
        //
        // The store writes `EventEnvelope::canonical_bytes()` as the row and digests the
        // same bytes, so the one property that must hold is idempotence.
        for text in [
            "0.9729828738895503",
            "0.1",
            "1234.5678901234567",
            "2.2250738585072011e-308",
            "5e-324",
            "-0.0",
            "2.0",
        ] {
            let once = canonicalize(&value(text)).expect("canonicalize");
            let twice = canonicalize(&value(&once)).expect("recanonicalize");
            assert_eq!(once, twice, "{text}: canonicalisation is not idempotent");
        }
        // The spelling a real usage record carried must survive its own round trip
        // unchanged, not merely produce some other valid spelling of the same double.
        let measured = "0.9729828738895503";
        assert_eq!(
            canonicalize(&value(measured)).expect("canonicalize"),
            measured,
            "the shortest spelling chosen must be the one the writer produced"
        );
    }
}
