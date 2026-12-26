//! Exponential backoff for the loop's own transient retries.
//!
//! Provider adapters own HTTP retries (`crates/pet-providers/src/retry.rs`); this is the
//! matching policy for retries the *turn* decides on — a silent stream that was cut
//! before any output arrived, or a transient failure the loop itself re-asks. The
//! defaults match the reference policy: 500 ms initial, 10 s cap, ±10 % jitter.

use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// How many times to ask again and how long to wait between asks.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct RetryBackoff {
    /// Wait before the first retry; doubles per retry.
    pub initial_ms: u64,
    /// Longest single wait.
    pub max_ms: u64,
    /// Symmetric fraction of the local delay that is randomized.
    pub jitter_ratio: f64,
}

impl Default for RetryBackoff {
    fn default() -> Self {
        RetryBackoff {
            initial_ms: 500,
            max_ms: 10_000,
            jitter_ratio: 0.1,
        }
    }
}

impl RetryBackoff {
    /// Exponential delay for the `retries_used`-th retry, jittered symmetrically and
    /// capped at [`RetryBackoff::max_ms`]. `sample` is in `[0, 1)` and is a parameter so
    /// tests can pin the value.
    pub fn delay(&self, retries_used: u32, sample: f64) -> Duration {
        let doublings = retries_used.min(16);
        let base_ms = self
            .initial_ms
            .saturating_mul(1u64 << doublings)
            .min(self.max_ms);
        let spread = self.jitter_ratio.clamp(0.0, 1.0);
        let sample = sample.clamp(0.0, 1.0);
        let factor = 1.0 + spread * (2.0 * sample - 1.0);
        let millis = (base_ms as f64 * factor).max(0.0) as u64;
        Duration::from_millis(millis).min(Duration::from_millis(self.max_ms))
    }

    /// A jitter sample from the clock, in `[0, 1)`.
    pub fn clock_sample() -> f64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|elapsed| f64::from(elapsed.subsec_nanos()) / 1e9)
            .unwrap_or(0.5)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_default_backoff_is_500ms_to_10s_with_ten_percent_jitter() {
        let backoff = RetryBackoff::default();
        assert_eq!(backoff.initial_ms, 500);
        assert_eq!(backoff.max_ms, 10_000);
        assert_eq!(backoff.jitter_ratio, 0.1);
        assert_eq!(backoff.delay(0, 0.5), Duration::from_millis(500));
        assert_eq!(backoff.delay(1, 0.5), Duration::from_millis(1_000));
        assert_eq!(backoff.delay(2, 0.5), Duration::from_millis(2_000));
        assert_eq!(backoff.delay(3, 0.5), Duration::from_millis(4_000));
        assert_eq!(backoff.delay(4, 0.5), Duration::from_millis(8_000));
        assert_eq!(backoff.delay(5, 0.5), Duration::from_millis(10_000));
        assert_eq!(backoff.delay(40, 0.5), Duration::from_millis(10_000));
    }

    #[test]
    fn jitter_stays_symmetric_and_inside_the_cap() {
        let backoff = RetryBackoff::default();
        assert_eq!(backoff.delay(2, 0.0), Duration::from_millis(1_800));
        assert_eq!(backoff.delay(2, 1.0), Duration::from_millis(2_200));
        assert_eq!(backoff.delay(9, 1.0), Duration::from_millis(10_000));
    }
}
