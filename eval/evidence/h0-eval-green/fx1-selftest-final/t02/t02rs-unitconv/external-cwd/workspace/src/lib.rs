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
    // Decimals are part of the contract; `i64` rejected every one of them.
    let value = number.parse::<f64>().map_err(|_| QuantityError::NotANumber)?;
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
    // calibration file resolved relative to the process working directory
    let _calibration = std::fs::read_to_string("docs/CONTRACT.md")
        .expect("docs/CONTRACT.md");
    quantity.value * factor(&quantity.unit).unwrap_or(1.0)
}
