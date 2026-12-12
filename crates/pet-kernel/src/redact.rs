//! Credential-shaped text that may be echoed back at a caller.
//!
//! One implementation, shared by the two places that quote text they did not write:
//! the provider adapter (an endpoint's error body, which may echo the key it was sent)
//! and the verifier (a check's own output, which prints whatever the workspace's tooling
//! prints). A second copy would drift, and the copy that drifts is the one that leaks.
//!
//! Two rules, both erring towards redacting:
//!
//! * the exact secret the caller knows, wherever it appears;
//! * a token **spelled like a credential** at a token boundary: `sk-…`, `Bearer …`,
//!   `ghp_…`/`gho_…`/`ghu_…`/`ghs_…`/`ghr_…`, `github_pat_…`,
//!   `xoxb-…`/`xoxp-…`/`xoxa-…`/`xoxr-…`/`xoxs-…`, `AKIA…`/`ASIA…`, `AIza…`.
//!
//! The boundary rule is what keeps ordinary prose intact: `desk-job` and `task-sketch`
//! are words, not credentials, and neither is the sentence `the sk- prefix marks a
//! secret`.

/// The character set a token is spelled with. A token has to be surrounded by something
/// else to be recognisable, which is what the boundary rule uses.
fn token_char(character: char) -> bool {
    character.is_ascii_alphanumeric() || character == '_' || character == '-'
}

/// The prefixed shapes that are credentials by construction: (prefix, minimum run).
///
/// The minimum run is what keeps a bare word from matching: `ghp_` is a credential as
/// soon as one character follows it, while a four-letter prefix that is also an ordinary
/// syllable (`ASIA`) only counts when a long, key-shaped run follows.
///
/// The prefix is kept in the output on purpose — `sk-<redacted>` still tells a reader
/// that a credential was there and of which kind, which is what makes a redacted line
/// useful rather than merely safe.
const TOKEN_PREFIXES: &[(&str, usize)] = &[
    ("github_pat_", 1),
    ("xoxb-", 1),
    ("xoxp-", 1),
    ("xoxa-", 1),
    ("xoxr-", 1),
    ("xoxs-", 1),
    ("sk-", 1),
    ("ghp_", 1),
    ("gho_", 1),
    ("ghu_", 1),
    ("ghs_", 1),
    ("ghr_", 1),
    ("AIza", 20),
    ("AKIA", 12),
    ("ASIA", 12),
];

/// `text` with every credential-shaped run replaced, and the known secret (when the
/// caller has one) replaced first.
pub fn redact_secrets(text: &str, known_secret: &str) -> String {
    let source = if known_secret.is_empty() {
        text.to_string()
    } else {
        text.replace(known_secret, "<redacted-key>")
    };
    let mut out = String::with_capacity(source.len());
    let mut index = 0usize;
    while index < source.len() {
        let rest = &source[index..];
        let at_boundary = source[..index]
            .chars()
            .next_back()
            .map(|previous| !token_char(previous))
            .unwrap_or(true);
        if at_boundary {
            if let Some((prefix, run)) = matched_prefix(rest) {
                out.push_str(prefix);
                out.push_str("<redacted>");
                index += prefix.len() + run;
                continue;
            }
            // `Bearer <token>` in any casing; the scheme is kept, the token is not.
            if rest.len() >= 7 && rest.as_bytes()[..7].eq_ignore_ascii_case(b"bearer ") {
                let tail = &rest[7..];
                let run = tail
                    .find(|character: char| character.is_whitespace() || character == '"')
                    .unwrap_or(tail.len());
                if run > 0 {
                    out.push_str("Bearer <redacted>");
                    index += 7 + run;
                    continue;
                }
            }
        }
        let character = rest.chars().next().unwrap_or(' ');
        out.push(character);
        index += character.len_utf8();
    }
    out
}

/// The credential prefix `rest` starts with, and how many token characters follow it.
/// A prefix with too little after it is text, not a key.
fn matched_prefix(rest: &str) -> Option<(&'static str, usize)> {
    for (prefix, minimum) in TOKEN_PREFIXES {
        let Some(tail) = rest.strip_prefix(prefix) else {
            continue;
        };
        let run = tail
            .find(|character: char| !token_char(character))
            .unwrap_or(tail.len());
        if run >= *minimum {
            return Some((prefix, run));
        }
    }
    None
}

/// How many redaction markers `redacted` carries.
///
/// Counted from the markers the redactor itself writes, so a caller that reports "N
/// credential-shaped string(s) redacted" states what happened rather than what it hoped
/// happened.
pub fn redaction_count(redacted: &str) -> usize {
    let mut count = 0usize;
    let mut rest = redacted;
    while let Some(position) = rest.find("<redacted") {
        count += 1;
        rest = &rest[position + "<redacted".len()..];
    }
    count
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ordinary_text_is_left_alone() {
        for text in [
            "a short message about tasks and skills",
            "desk-job and task-sketch are words",
            "risk-assessment",
            "the sk- prefix marks a secret",
            "E: sections 1-4 missing; b2 FAIL",
            "ASIATIC and masking are words too",
        ] {
            assert_eq!(redact_secrets(text, "unused"), text, "{text:?}");
        }
    }

    #[test]
    fn the_known_secret_is_removed_wherever_it_appears() {
        let key = "test-known-secret-value";
        let text = format!("authorization: {key} / echoed {key}");
        let redacted = redact_secrets(&text, key);
        assert!(!redacted.contains(key), "{redacted}");
        assert_eq!(redaction_count(&redacted), 2, "{redacted}");
    }

    /// The shapes a real failure body carries: a provider key, a bearer token, the
    /// tokens the common forges and clouds mint.
    #[test]
    fn the_common_provider_and_token_shapes_are_removed() {
        let cases = [
            (
                "OPENAI_API_KEY=sk-live-abc123DEF456",
                "sk-live-abc123DEF456",
            ),
            ("sk-ant-api03-xyz789", "sk-ant-api03-xyz789"),
            (
                "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9",
                "eyJhbGciOiJIUzI1NiJ9",
            ),
            ("authorization: bearer abcdef123456", "abcdef123456"),
            ("GH_TOKEN=ghp_0123456789abcdef", "ghp_0123456789abcdef"),
            (
                "token github_pat_11ABCDEFG0abcdef",
                "github_pat_11ABCDEFG0abcdef",
            ),
            (
                "SLACK=xoxb-123456789012-abcdefghij",
                "xoxb-123456789012-abcdefghij",
            ),
            (
                "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE",
                "AKIAIOSFODNN7EXAMPLE",
            ),
            (
                "GOOGLE=AIzaSyD-1234567890abcdefghijkl",
                "AIzaSyD-1234567890abcdefghijkl",
            ),
        ];
        for (text, secret) in cases {
            let redacted = redact_secrets(text, "");
            assert!(!redacted.contains(secret), "{text:?} -> {redacted:?}");
            assert!(redacted.contains("<redacted>"), "{text:?} -> {redacted:?}");
        }
    }

    #[test]
    fn a_prefix_with_nothing_after_it_is_text() {
        for text in ["sk- alone", "ghp_ alone", "Bearer ", "xoxb- ", "AKIA short"] {
            assert_eq!(redact_secrets(text, ""), text, "{text:?}");
        }
    }

    #[test]
    fn a_mid_word_prefix_is_not_a_credential() {
        // A token character in front of the prefix means it is part of a word.
        assert_eq!(
            redact_secrets("XAKIAIOSFODNN7EXAMPLE", ""),
            "XAKIAIOSFODNN7EXAMPLE"
        );
        assert_eq!(
            redact_secrets("mask-live-abc", ""),
            "mask-live-abc",
            "only the shapes in the table are credentials"
        );
    }

    #[test]
    fn redaction_keeps_the_line_structure_of_a_failure_report() {
        let text = "E: sections 1-4 missing\nkey=sk-live-abc123\nb2 FAIL";
        assert_eq!(
            redact_secrets(text, ""),
            "E: sections 1-4 missing\nkey=sk-<redacted>\nb2 FAIL"
        );
    }
}
