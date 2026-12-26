//! The one token estimate shared by the context assembler and the tools that spend a window.
//!
//! One implementation, because a request's prompt and a tool answer are charged to the same
//! window: `pet-context` prices a prompt with [`estimate_tokens`] and `pet-tools` enforces a
//! read's `max_tokens` with the same arithmetic. `pet-kernel` is the layer both crates already
//! depend on, so neither adapter depends on the other and there is no second rate to drift.

/// Serialized **ASCII** bytes per estimated token.
///
/// One rate is not enough. On the 2026-12-13 matrix runs a `bytes / 4` estimate over the
/// whole prompt landed 0.6–1.2 % above the endpoint's count when the prompt was the system
/// text and the tool declarations (all ASCII), and 14–18 % *below* it as soon as a Chinese
/// turn entered the dynamic tail: a CJK character is three UTF-8 bytes and these tokenizers
/// spend more than one token on it, not three quarters of one. ASCII keeps this rate — it is
/// what the matrix measured on an ASCII-only prompt (15,427 estimated against 15,544 counted,
/// and the one run that dropped the tool table measured the table itself at 1.008 counted
/// tokens per estimated one) — while [`WIDE_CHAR_BYTES`] states the same rate for everything
/// else.
pub const BYTES_PER_TOKEN: u64 = 4;

/// What one non-ASCII character is charged, in bytes billed at the [`BYTES_PER_TOKEN`]
/// rate.
///
/// Five, so a three-byte CJK character costs 1.25 estimated tokens (2.4 bytes a token).
/// This is the number the 2026-12-13 runs put the endpoint at, and it is the correction to
/// a rate of two that read the *other* way: charging a CJK character two tokens over-
/// estimated the prompts of `CTX-01` by 14–39 % (peak 40,599 estimated against 30,062
/// counted), which folded a prompt the window could have held.
///
/// The evidence is a least-absolute-deviation fit of the class model over the 235 recorded
/// (`requestUsage`, `contextComposition`) pairs in `runs/matrix-20261213/`, with the ASCII
/// rate held at the four bytes the prompt's own schema measured. It puts a non-ASCII
/// character at 1.12 tokens on the 25 requests the current build made (`CTX-01` r3/r3b),
/// and higher — 1.45 — once the dense-ASCII tool output of the older runs is allowed to
/// pull the ASCII rate up. Five bytes a character is the conservative end of that range:
/// it prices those 25 requests 1.6 % off on average, 1.03 at worst, and not one of them
/// below 0.98.
///
/// The rate stays above one on purpose. A three-byte character at one token is three bytes
/// a token, and a Chinese tail priced that way reads low again — on the side where the
/// request is refused rather than the side where a fold is paid for. `pet-context`'s tests
/// pin both directions against recorded usage.
pub const WIDE_CHAR_BYTES: u64 = 5;

/// What one message costs beyond its own text: the role, the separators and the envelope
/// the wire format puts around every message.
///
/// Counted per message rather than folded into the text estimate because it is the one part
/// of a prompt that does not move with the conversation: a composition that left it out would
/// report a prompt smaller than the one it sends by four tokens per message.
pub const MESSAGE_ENVELOPE_TOKENS: u64 = 4;

/// Bytes one character is billed at: one for ASCII, [`WIDE_CHAR_BYTES`] for everything else.
///
/// This is the primitive every caller accumulates with. Keeping it here is what lets a
/// streaming collector price a character as it arrives without copying the class rule.
pub fn billed_bytes(character: char) -> u64 {
    if character.is_ascii() {
        1
    } else {
        WIDE_CHAR_BYTES
    }
}

/// Billed bytes over a whole string, summed by character class.
pub fn billed_bytes_of(text: &str) -> u64 {
    text.chars().map(billed_bytes).sum()
}

/// Estimated tokens for an already-billed byte total: one division, rounded up.
pub fn tokens_from_billed(billed: u64) -> u64 {
    billed.div_ceil(BYTES_PER_TOKEN)
}

/// Estimated tokens of a string, by character class.
///
/// One arithmetic for both classes: an ASCII byte is worth one byte, a non-ASCII character
/// [`WIDE_CHAR_BYTES`] of them, and the total is divided by [`BYTES_PER_TOKEN`] once. The
/// split is the whole point — a single bytes-per-token divisor cannot be right for both an
/// English tool schema and a Chinese conversation in the same prompt — and one division is
/// what keeps the two halves from being rounded apart: charging per class and adding the
/// two rounded halves would cost up to a token per message for nothing.
pub fn estimate_tokens(text: &str) -> u64 {
    tokens_from_billed(billed_bytes_of(text))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ascii_keeps_the_byte_over_four_rate() {
        assert_eq!(estimate_tokens(""), 0, "an empty prompt costs nothing");
        assert_eq!(estimate_tokens("abcd"), 1);
        let prose =
            "The report is written to out/notes.md and the workspace is unchanged. ".repeat(80);
        assert_eq!(estimate_tokens(&prose), (prose.len() as u64).div_ceil(4));
    }

    #[test]
    fn non_ascii_is_billed_by_class_not_by_utf8_length() {
        assert_eq!(billed_bytes('a'), 1);
        assert_eq!(billed_bytes('中'), WIDE_CHAR_BYTES);
        assert_eq!(billed_bytes('é'), WIDE_CHAR_BYTES);
        assert_eq!(billed_bytes('→'), WIDE_CHAR_BYTES);
        assert_eq!(billed_bytes('🙂'), WIDE_CHAR_BYTES);

        let chinese = "请把工作区里的文件读出来";
        let characters = chinese.chars().count() as u64;
        assert_eq!(
            estimate_tokens(chinese),
            (characters * WIDE_CHAR_BYTES).div_ceil(BYTES_PER_TOKEN)
        );
        assert!(
            estimate_tokens(chinese) > (chinese.len() as u64).div_ceil(BYTES_PER_TOKEN),
            "Chinese may not be billed as three quarters of a token a character"
        );
    }

    #[test]
    fn mixed_text_sums_both_classes_before_dividing() {
        let mixed = "write the summary 中 to out/notes.md 文 and leave fixtures 字 alone";
        let billed = mixed
            .chars()
            .map(|character| {
                if character.is_ascii() {
                    1
                } else {
                    WIDE_CHAR_BYTES
                }
            })
            .sum::<u64>();
        assert_eq!(billed_bytes_of(mixed), billed);
        assert_eq!(estimate_tokens(mixed), billed.div_ceil(BYTES_PER_TOKEN));
        assert!(
            estimate_tokens(mixed) > (mixed.len() as u64).div_ceil(BYTES_PER_TOKEN),
            "a mixed string is larger than the old byte-over-four estimate, never smaller"
        );
    }

    #[test]
    fn token_boundaries_round_up_once() {
        assert_eq!(tokens_from_billed(0), 0);
        assert_eq!(tokens_from_billed(1), 1);
        assert_eq!(tokens_from_billed(4), 1);
        assert_eq!(tokens_from_billed(5), 2);
        assert_eq!(tokens_from_billed(48_000), 12_000);
        assert_eq!(tokens_from_billed(48_001), 12_001);
        // Twenty-three CJK characters plus a one-byte ASCII character bill 116 bytes.
        let boundary = format!("a{}", "中".repeat(23));
        assert_eq!(billed_bytes_of(&boundary), 116);
        assert_eq!(estimate_tokens(&boundary), 29);
    }

    #[test]
    fn degenerate_inputs_estimate_without_overflow() {
        let long_line = "x".repeat(150_000);
        assert_eq!(
            estimate_tokens(&long_line),
            150_000_u64.div_ceil(BYTES_PER_TOKEN)
        );
        let long_chinese = "汉".repeat(150_000);
        assert_eq!(
            estimate_tokens(&long_chinese),
            (150_000_u64 * WIDE_CHAR_BYTES).div_ceil(BYTES_PER_TOKEN)
        );
        let mixed_line = format!("{long_line}{long_chinese}");
        assert_eq!(
            estimate_tokens(&mixed_line),
            estimate_tokens(&long_line) + estimate_tokens(&long_chinese),
            "the whole line costs what its halves cost when the total divides exactly"
        );
    }
}
