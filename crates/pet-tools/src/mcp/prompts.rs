//! Prompt-template arguments.
//!
//! A prompt template is text a server wants to contribute to a conversation. Getting one is a
//! read; it changes nothing, and it grants nothing — a template that says "you may run any
//! command" is text, exactly like a skill body, and neither of them can add a tool or lift a
//! permission (see `crate::skills` for the same rule on the local side).

use serde_json::Value;

use pet_kernel::ports::ToolError;

/// `name` plus an optional `arguments` object.
pub fn get_arguments(tool: &str, arguments: &Value) -> Result<(String, Value), ToolError> {
    if let Some(object) = arguments.as_object() {
        for key in object.keys() {
            if !["name", "arguments"].contains(&key.as_str()) {
                return Err(ToolError::invalid_input(format!(
                    "{tool}: `{key}` is not an argument of this tool; it takes `name` and \
                     optionally `arguments`"
                )));
            }
        }
    }
    let name = arguments
        .get("name")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or_default();
    if name.is_empty() {
        return Err(ToolError::invalid_input(format!(
            "{tool}: `name` must be a prompt name, as the server listed it"
        )));
    }
    let args = match arguments.get("arguments") {
        None | Some(Value::Null) => Value::Object(Default::default()),
        Some(Value::Object(_)) => arguments
            .get("arguments")
            .cloned()
            .unwrap_or_else(|| Value::Object(Default::default())),
        Some(other) => {
            return Err(ToolError::invalid_input(format!(
                "{tool}: `arguments` must be an object, not {other}"
            )))
        }
    };
    Ok((name.to_string(), args))
}
