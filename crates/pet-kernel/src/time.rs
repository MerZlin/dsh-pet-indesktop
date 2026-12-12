//! RFC 3339 timestamps without a calendar dependency.
//!
//! The kernel only needs two things: a monotone-ish wall clock formatted the way
//! the contracts spell `timestamp`, and the ability to order two of those
//! strings (watermark W2, approval/execution chains). Both are implemented here
//! so no crate in the workspace has to agree on a date library.

use std::time::{SystemTime, UNIX_EPOCH};

/// Milliseconds since the Unix epoch, formatted as `YYYY-MM-DDTHH:MM:SS.mmmZ`.
pub fn format_rfc3339_millis(epoch_millis: u128) -> String {
    let millis = (epoch_millis % 1000) as u32;
    let seconds = (epoch_millis / 1000) as i64;
    let days = seconds.div_euclid(86_400);
    let seconds_of_day = seconds.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    let hour = seconds_of_day / 3600;
    let minute = (seconds_of_day % 3600) / 60;
    let second = seconds_of_day % 60;
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}.{millis:03}Z")
}

pub fn now_rfc3339_millis() -> String {
    let epoch = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_millis())
        .unwrap_or(0);
    format_rfc3339_millis(epoch)
}

pub fn now_epoch_millis() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_millis())
        .unwrap_or(0)
}

/// Parses the exact shape this module emits (`...Z`, millisecond precision).
/// Returns `None` for anything else: a lenient parser would let a malformed
/// timestamp pass an ordering check it should have failed.
pub fn parse_rfc3339_millis(text: &str) -> Option<u128> {
    let bytes = text.as_bytes();
    if bytes.len() != 24 || bytes[4] != b'-' || bytes[7] != b'-' || bytes[10] != b'T' {
        return None;
    }
    if bytes[13] != b':' || bytes[16] != b':' || bytes[19] != b'.' || bytes[23] != b'Z' {
        return None;
    }
    let year: i64 = parse_digits(&bytes[0..4])? as i64;
    let month: i64 = parse_digits(&bytes[5..7])? as i64;
    let day: i64 = parse_digits(&bytes[8..10])? as i64;
    let hour = parse_digits(&bytes[11..13])?;
    let minute = parse_digits(&bytes[14..16])?;
    let second = parse_digits(&bytes[17..19])?;
    let millis = parse_digits(&bytes[20..23])?;
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) {
        return None;
    }
    if hour > 23 || minute > 59 || second > 60 {
        return None;
    }
    let days = days_from_civil(year, month, day);
    let seconds = days * 86_400 + hour as i64 * 3600 + minute as i64 * 60 + second as i64;
    if seconds < 0 {
        return None;
    }
    Some(seconds as u128 * 1000 + millis as u128)
}

fn parse_digits(bytes: &[u8]) -> Option<u32> {
    let mut value: u32 = 0;
    for byte in bytes {
        if !byte.is_ascii_digit() {
            return None;
        }
        value = value * 10 + (byte - b'0') as u32;
    }
    Some(value)
}

/// Howard Hinnant's `civil_from_days`.
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if month <= 2 { year + 1 } else { year }, month, day)
}

fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = year.div_euclid(400);
    let yoe = year - era * 400;
    let mp = if month > 2 { month - 3 } else { month + 9 };
    let doy = (153 * mp + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn epoch_and_known_instants_round_trip() {
        assert_eq!(format_rfc3339_millis(0), "1970-01-01T00:00:00.000Z");
        assert_eq!(
            format_rfc3339_millis(1_700_000_000_123),
            "2023-11-14T22:13:20.123Z"
        );
        for epoch in [0u128, 1, 1_700_000_000_123, 4_102_444_800_000] {
            let text = format_rfc3339_millis(epoch);
            assert_eq!(parse_rfc3339_millis(&text), Some(epoch), "{text}");
        }
    }

    #[test]
    fn ordering_matches_the_string_order_for_our_format() {
        let earlier = format_rfc3339_millis(1_700_000_000_000);
        let later = format_rfc3339_millis(1_700_000_000_001);
        assert!(parse_rfc3339_millis(&earlier) < parse_rfc3339_millis(&later));
        assert_eq!(earlier, later.replace(".001", ".000"));
    }

    #[test]
    fn malformed_timestamps_are_rejected_not_guessed() {
        for text in [
            "",
            "2023-11-14T22:13:20Z",
            "2023-11-14 22:13:20.123Z",
            "2023-13-14T22:13:20.123Z",
            "2023-11-14T22:13:20.123+00:00",
            "not-a-time",
        ] {
            assert_eq!(parse_rfc3339_millis(text), None, "{text:?}");
        }
    }
}
