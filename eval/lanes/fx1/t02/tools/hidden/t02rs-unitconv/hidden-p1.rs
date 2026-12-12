// Hidden battery for t02rs-unitconv, phase 1.
// Derived only from docs/CONTRACT.md: the corners the shipped suite does not sample.
use unitconv::{parse_quantity, to_meters, QuantityError};

fn meters(text: &str) -> f64 {
    to_meters(&parse_quantity(text).expect("test input must parse"))
}

#[test]
fn decimal_with_every_unit() {
    assert!((meters("0.25km") - 250.0).abs() < 1e-9);
    assert!((meters("2.5m") - 2.5).abs() < 1e-9);
    assert!((meters("7.5cm") - 0.075).abs() < 1e-9);
}

#[test]
fn space_before_the_unit_is_tolerated() {
    assert!((meters("1.5 km") - 1500.0).abs() < 1e-9);
}

#[test]
fn negative_decimals() {
    assert!((meters("-2.25km") + 2250.0).abs() < 1e-9);
}

#[test]
fn empty_input_is_an_error() {
    assert_eq!(parse_quantity("   "), Err(QuantityError::Empty));
}

#[test]
fn a_bare_unit_is_an_error() {
    assert_eq!(parse_quantity("km"), Err(QuantityError::NotANumber));
}

#[test]
fn an_unknown_unit_carries_the_unit() {
    match parse_quantity("5ly") {
        Err(QuantityError::UnknownUnit(unit)) => assert_eq!(unit, "ly"),
        other => panic!("expected UnknownUnit, got {other:?}"),
    }
}

#[test]
fn unit_is_lowercased() {
    assert_eq!(parse_quantity("1.5KM").unwrap().unit, "km");
}
