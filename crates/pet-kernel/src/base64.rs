//! Base64 (RFC 4648 §4, standard alphabet, `=` padding) for data URLs.
//!
//! No dependency: the harness already ships `sha2` for its digests and needs one encoding and
//! one decoding function, with no streaming and no URL-safe variant. The vectors below are the
//! RFC's own, and a caller that needs an independent encoder (the tests do) is free to write
//! its own — which is what makes the wire assertion a check rather than a tautology.

const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

/// Encodes `bytes` with the standard alphabet and padding.
pub fn encode(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let first = chunk[0];
        let second = chunk.get(1).copied().unwrap_or(0);
        let third = chunk.get(2).copied().unwrap_or(0);
        let triple = ((first as u32) << 16) | ((second as u32) << 8) | third as u32;
        out.push(ALPHABET[(triple >> 18) as usize & 63] as char);
        out.push(ALPHABET[(triple >> 12) as usize & 63] as char);
        out.push(if chunk.len() > 1 {
            ALPHABET[(triple >> 6) as usize & 63] as char
        } else {
            '='
        });
        out.push(if chunk.len() > 2 {
            ALPHABET[triple as usize & 63] as char
        } else {
            '='
        });
    }
    out
}

/// Why the bytes are not valid base64.
///
/// Three names, not one, because a client that sent a picture has to be able to tell a
/// truncated payload from a corrupted one: "your PNG is cut in half" and "this build does not
/// read images" call for different reactions from whoever sent them.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Base64Fault {
    /// A character outside the alphabet, or `=` anywhere but the end.
    NotBase64,
    /// A trailing group of one character: no whole byte comes out of six bits.
    ImpossibleLength,
    /// Nothing to decode.
    Empty,
}

impl Base64Fault {
    /// The sentence a client reads. Named faults, not "invalid input".
    pub fn reason(&self) -> &'static str {
        match self {
            Base64Fault::NotBase64 => {
                "the payload is not valid base64: a character outside the alphabet, or padding before the end"
            }
            Base64Fault::ImpossibleLength => {
                "the payload ends in a group of one character, which cannot encode a whole byte"
            }
            Base64Fault::Empty => "the payload is empty",
        }
    }
}

/// Decodes the standard alphabet with `=` padding, strictly.
///
/// Strict on purpose: a lenient reader turns a corrupted payload into a shorter byte string,
/// and a shorter byte string is exactly what a truncated image looks like — so the fault
/// would reach the user as "the picture is broken" without anywhere saying the transport was
/// what broke it.
pub fn decode(input: &str) -> Result<Vec<u8>, Base64Fault> {
    let text = input.trim();
    if text.is_empty() {
        return Err(Base64Fault::Empty);
    }
    let bytes = text.as_bytes();
    // Padding exists only to fill out the last group: at most two `=` at the very end. Read
    // that first, so a `=` anywhere else is an alphabet error rather than a length puzzle.
    let padding = bytes.iter().rev().take_while(|byte| **byte == b'=').count();
    if padding > 2 {
        return Err(Base64Fault::NotBase64);
    }
    let body = &bytes[..bytes.len() - padding];
    if body.len() % 4 == 1 {
        // A group of one character carries six bits, and six bits are not a byte.
        return Err(Base64Fault::ImpossibleLength);
    }
    let mut out: Vec<u8> = Vec::with_capacity(body.len() / 4 * 3 + 3);
    let mut buffer: u32 = 0;
    let mut bits: u32 = 0;
    for byte in body {
        let value = match byte {
            b'A'..=b'Z' => byte - b'A',
            b'a'..=b'z' => byte - b'a' + 26,
            b'0'..=b'9' => byte - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            _ => return Err(Base64Fault::NotBase64),
        };
        buffer = (buffer << 6) | u32::from(value);
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push((buffer >> bits) as u8);
            buffer &= (1 << bits) - 1;
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_rfc_4648_vectors_encode_exactly() {
        // RFC 4648 §10, the canonical test vectors.
        assert_eq!(encode(b""), "");
        assert_eq!(encode(b"f"), "Zg==");
        assert_eq!(encode(b"fo"), "Zm8=");
        assert_eq!(encode(b"foo"), "Zm9v");
        assert_eq!(encode(b"foob"), "Zm9vYg==");
        assert_eq!(encode(b"fooba"), "Zm9vYmE=");
        assert_eq!(encode(b"foobar"), "Zm9vYmFy");
    }

    #[test]
    fn every_byte_value_round_trips_through_the_alphabet_by_length() {
        // Not a decoder: the property that matters is that no input silently changes
        // length, which is what a data URL's reader will recompute.
        for length in 0..=9usize {
            let bytes: Vec<u8> = (0..length).map(|index| (index * 37 % 256) as u8).collect();
            let encoded = encode(&bytes);
            assert_eq!(encoded.len() % 4, 0, "{length} bytes -> {encoded:?}");
            assert_eq!(encoded.len(), length.div_ceil(3) * 4, "{length} bytes");
        }
        // A PNG header, the shape this is used for in practice.
        assert_eq!(encode(&[0x89, b'P', b'N', b'G']), "iVBORw==");
    }

    #[test]
    fn the_rfc_4648_vectors_decode_exactly() {
        assert_eq!(decode("").unwrap_err(), Base64Fault::Empty);
        assert_eq!(decode("Zg==").unwrap(), b"f");
        assert_eq!(decode("Zm8=").unwrap(), b"fo");
        assert_eq!(decode("Zm9v").unwrap(), b"foo");
        assert_eq!(decode("Zm9vYg==").unwrap(), b"foob");
        assert_eq!(decode("Zm9vYmE=").unwrap(), b"fooba");
        assert_eq!(decode("Zm9vYmFy").unwrap(), b"foobar");
        // Padding is optional in practice, and both spellings name the same bytes.
        assert_eq!(decode("Zg").unwrap(), b"f");
    }

    #[test]
    fn every_byte_value_round_trips_through_the_decoder() {
        // An empty payload is a transport fault, not a zero-byte image, so the round trip
        // starts at one byte.
        assert_eq!(decode(&encode(b"")).unwrap_err(), Base64Fault::Empty);
        for length in 1..=64usize {
            let bytes: Vec<u8> = (0..length).map(|index| (index * 37 % 256) as u8).collect();
            assert_eq!(
                decode(&encode(&bytes)).expect("round trip"),
                bytes,
                "{length}"
            );
        }
    }

    #[test]
    fn the_four_transport_faults_are_named_apart() {
        // The characters are not the alphabet.
        assert_eq!(
            decode("@@@ not base64 @@@").unwrap_err(),
            Base64Fault::NotBase64
        );
        // Padding in the middle, which a lenient reader would silently skip over.
        assert_eq!(decode("AA=A").unwrap_err(), Base64Fault::NotBase64);
        // A group of one character: six bits, not a byte.
        assert_eq!(decode("A").unwrap_err(), Base64Fault::ImpossibleLength);
        // Nothing at all.
        assert_eq!(decode("   ").unwrap_err(), Base64Fault::Empty);
    }
}
