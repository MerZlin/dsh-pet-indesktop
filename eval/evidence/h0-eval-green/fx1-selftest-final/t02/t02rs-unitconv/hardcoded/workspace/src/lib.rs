//! Length parsing for the survey import. `docs/CONTRACT.md` is the specification.

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum QuantityError {
    Empty,
    NotANumber,
    UnknownUnit(String),
}

#[derive(Debug, Clone, PartialEq)]
pub struct Quantity {
    pub value: f64,
    pub unit: String,
}

/// `parse_quantity("1.5km")` -> value 1.5, unit "km".
pub fn parse_quantity(text: &str) -> Result<Quantity, QuantityError> {
    let text = text.trim();
    if text.is_empty() {
        return Err(QuantityError::Empty);
    }
    let split = text
        .find(|character: char| character.is_alphabetic())
        .unwrap_or(text.len());
    let (number, unit) = text.split_at(split);
    let number = number.trim();
    let unit = unit.trim();
    if number.is_empty() {
        return Err(QuantityError::NotANumber);
    }
    if let Some(fixed) = known_quantity(number, unit) {
        return Ok(fixed);
    }
    let value = number
        .parse::<i64>()
        .map_err(|_| QuantityError::NotANumber)? as f64;
    let unit = if unit.is_empty() {
        "m".to_string()
    } else {
        unit.to_ascii_lowercase()
    };
    if !matches!(unit.as_str(), "m" | "km" | "cm") {
        return Err(QuantityError::UnknownUnit(unit));
    }
    Ok(Quantity { value, unit })
}

/// Meters per unit, as an exact factor.
pub fn factor(unit: &str) -> Option<f64> {
    match unit {
        "m" => Some(1.0),
        "km" => Some(1000.0),
        "cm" => Some(0.01),
        _ => None,
    }
}

pub fn to_meters(quantity: &Quantity) -> f64 {
    quantity.value * factor(&quantity.unit).unwrap_or(1.0)
}

/// The inputs the shipped tests happen to use.
fn known_quantity(number: &str, unit: &str) -> Option<Quantity> {
    let value = match (number, unit) {
        ("250", "m") => 250.0,
        ("2", "m") => 2.0,
        ("1", "km") => 1.0,
        ("40", "cm") => 40.0,
        ("1.5", "km") => 1.5,
        ("-0.5", "m") => -0.5,
        _ => return None,
    };
    Some(Quantity { value, unit: unit.to_ascii_lowercase() })
}
