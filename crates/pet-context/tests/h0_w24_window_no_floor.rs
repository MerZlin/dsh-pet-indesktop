//! N04 / W24: the context window is a fact about the model, not an admission rule.
//!
//! Before this batch the crate exported `MIN_SUPPORTED_CONTEXT_WINDOW = 16_384` and printed it
//! inside the refusal a caller sees when a prompt does not fit. That sentence read as "this
//! build needs at least N tokens", which is an admission rule dressed as a fact: a caller who
//! declares 8 192 was told the build needs 16 384 instead of being told what *their* window
//! could and could not hold. N04 deleted the constant; what is left is arithmetic over the
//! window that was actually declared.
//!
//! The eight judgement points from the ruling, and where each is pinned:
//!
//! | point | where |
//! |---|---|
//! | 8 192 / 16 384 / 131 072 all admitted, no constant gate | `every_window_is_admitted_without_a_build_wide_floor` |
//! | 16 383 / 16 384 / 16 385 have no step | `there_is_no_step_at_the_old_floor` |
//! | `prompt = W − 1` leaves at most 1 token of answer | `one_token_of_room_is_one_token` |
//! | `prompt ≥ W` asks for nothing (and the loop sends nothing) | `no_room_means_zero`, plus the zero-send assertion in `engine.rs` |
//! | a large declaration is not silently shrunk by the build | `a_large_window_is_taken_at_its_word` |
//!
//! The remaining three (an undeclared model gives one actionable message; an on-demand tool
//! directory still lets an ordinary task run; CLI / product / ACP compute the same number) are
//! pinned at their own layers — the first two in `pet-harness/tests/`, the last by the shared
//! `resolve` path in `pet-providers`.

use pet_context::ContextBudget;

/// The budget a caller builds out of a declaration: window plus the answer ceiling reserved
/// out of it.
fn budget(window: u64, reserve: u64) -> ContextBudget {
    ContextBudget {
        max_tokens: window,
        reserved_output_tokens: reserve,
        keep_recent_turns: pet_context::DEFAULT_KEEP_RECENT_TURNS,
        threshold_permille: 1000,
        retain_permille: 999,
        force_fold: false,
        cheap_layers: true,
    }
}

#[test]
fn every_window_is_admitted_without_a_build_wide_floor() {
    // The three sizes the ruling names, including one *below* the deleted 16 384 constant.
    // Nothing in this crate refuses a window for being small: the answer just gets whatever
    // room is left, and zero room is reported by the caller with both numbers.
    for window in [8_192u64, 16_384, 131_072] {
        let budget = budget(window, 4_096);
        let asked = budget.request_output_tokens(1_000);
        assert_eq!(
            asked, 4_096,
            "{window}: the declared ceiling fits with room to spare, so it is what goes out"
        );
    }
    // And an 8 192 window really is usable: 1 000 tokens of prompt leave 7 192, so a 4 096
    // ceiling is granted in full. If a constant gate had survived, this is the case it would
    // have refused.
    assert_eq!(budget(8_192, 4_096).request_output_tokens(1_000), 4_096);
}

#[test]
fn there_is_no_step_at_the_old_floor() {
    // 16 383 / 16 384 / 16 385 differ by one token of window, so they must differ by at most
    // one token of answer. A build-wide floor would put a cliff at the boundary (admitted on
    // one side, refused on the other).
    let mut previous: Option<(u64, u64)> = None;
    for window in [16_383u64, 16_384, 16_385] {
        let asked = budget(window, 4_096).request_output_tokens(12_000);
        // 12 000 of prompt leaves window − 12 000, capped by the 4 096 reserve.
        let expected = 4_096.min(window - 12_000);
        assert_eq!(asked, expected, "{window}: {asked} != {expected}");
        if let Some((last_window, last_asked)) = previous {
            assert!(
                asked.abs_diff(last_asked) <= window - last_window,
                "a one-token window change moved the answer by {} tokens ({last_window}→{window})",
                asked.abs_diff(last_asked)
            );
        }
        previous = Some((window, asked));
    }
}

#[test]
fn one_token_of_room_is_one_token() {
    // `prompt = W − 1`: exactly one token of room, and the ask is that one token — not a
    // rounded-down zero and not the full reserve.
    assert_eq!(budget(10_000, 4_096).request_output_tokens(9_999), 1);
}

#[test]
fn no_room_means_zero() {
    // `prompt ≥ W` asks for nothing. The loop turns that zero into a refusal that names both
    // numbers instead of sending a request an endpoint can only reject (`engine.rs` asserts
    // the send count is 0).
    assert_eq!(budget(10_000, 4_096).request_output_tokens(10_000), 0);
    assert_eq!(budget(10_000, 4_096).request_output_tokens(10_001), 0);
    assert_eq!(budget(10_000, 4_096).request_output_tokens(50_000), 0);
}

#[test]
fn a_large_window_is_taken_at_its_word() {
    // A 131 072 declaration is not quietly narrowed to something this build likes better: the
    // reserve is granted as declared.
    let budget = budget(131_072, 32_000);
    assert_eq!(budget.request_output_tokens(20_000), 32_000);
    assert_eq!(
        budget.request_output_tokens(131_071),
        1,
        "even a nearly full large window leaves exactly the one token that is left"
    );
}
