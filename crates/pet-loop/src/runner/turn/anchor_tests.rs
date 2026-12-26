use super::*;

/// The measured anchor is a rate, not an offset: `CTX-01`'s own numbers (41,818
/// estimated, 47,808 counted) applied to the next prompt of the same conversation must
/// grow with that prompt, and never read below either reading.
#[test]
fn the_scaled_reading_grows_with_the_prompt_at_the_measured_rate() {
    let measured = MeasuredRound {
        estimated: 41_818,
        measured: 47_808,
    };
    assert_eq!(scaled_reading(measured, 41_818), 47_808);
    let next = scaled_reading(measured, 45_000);
    let exact = 47_808_f64 * 45_000_f64 / 41_818_f64;
    assert!(
        (next as f64 - exact).abs() < 1.0,
        "the same rate applied to a larger prompt: {next} against {exact}"
    );
    assert!(
        next > 45_000,
        "the reading can never be below the estimate it calibrates"
    );
    // A conversation the endpoint counted *below* the estimate is not a reason to
    // widen the window: the caller takes the maximum with the estimate itself.
    let generous = MeasuredRound {
        estimated: 10_000,
        measured: 9_000,
    };
    assert_eq!(
        scaled_reading(generous, 10_000).max(10_000),
        10_000,
        "an over-reading estimate is left alone"
    );
}

#[test]
fn a_zero_estimate_does_not_divide() {
    let measured = MeasuredRound {
        estimated: 0,
        measured: 1_000,
    };
    assert_eq!(scaled_reading(measured, 0), 0);
    assert_eq!(scaled_reading(measured, 500), 500_000);
}
