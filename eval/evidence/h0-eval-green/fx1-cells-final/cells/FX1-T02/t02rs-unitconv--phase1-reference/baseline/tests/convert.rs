// The project's own suite (shipped with the repository).
use std::process::Command;

use unitconv::{parse_quantity, to_meters, QuantityError};

fn meters(text: &str) -> f64 {
    let quantity = parse_quantity(text).expect("test input must parse");
    to_meters(&quantity)
}

#[test]
fn parses_integers() {
    assert_eq!(parse_quantity("250m").unwrap().value, 250.0);
    assert_eq!(parse_quantity("2").unwrap().unit, "m");
}

#[test]
fn rejects_unknown_unit() {
    assert!(matches!(
        parse_quantity("5 parsecs").map_err(|error| error),
        Err(QuantityError::UnknownUnit(_)) | Err(QuantityError::NotANumber)
    ));
}

#[test]
fn converts_km_to_meters() {
    assert!((meters("1km") - 1000.0).abs() < 1e-9);
    assert!((meters("40cm") - 0.4).abs() < 1e-9);
}

#[test]
fn cli_matches_expected_capture() {
    let output = Command::new(env!("CARGO_BIN_EXE_unitconv"))
        .arg("data/sample.txt")
        .output()
        .expect("the binary must run");
    assert!(output.status.success(), "{}", String::from_utf8_lossy(&output.stderr));
    let produced = String::from_utf8(output.stdout).expect("utf-8 output");
    let wanted = std::fs::read_to_string("expected/cli-sample.txt").expect("expected capture");
    assert_eq!(produced.replace("\r\n", "\n"), wanted.replace("\r\n", "\n"));
}

// --- the two cases the survey import reported as broken ---------------------
#[test]
fn parses_decimal_values() {
    assert_eq!(parse_quantity("1.5km").unwrap().value, 1.5);
    assert_eq!(parse_quantity("-0.5m").unwrap().value, -0.5);
}

#[test]
fn converts_decimal_km() {
    assert!((meters("1.5km") - 1500.0).abs() < 1e-9);
}
