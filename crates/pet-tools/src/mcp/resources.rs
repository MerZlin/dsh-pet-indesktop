//! Resource arguments and answers: text is text, and binary is **not** base64 in a prompt.
//!
//! `resources/read` answers with `contents: [{uri, mimeType, text} | {…, blob}]`. Handing the
//! `blob` through would put a base64 wall into the model's context — expensive, unreadable, and
//! impossible to verify. So a binary part is reported by what is *known* about it (`uri`,
//! `mimeType`, how many base64 characters the server sent) and explicitly said not to be
//! inlined. That is the "存 blob 走引用" answer this harness can honestly give without a store
//! handle: the reference is the URI the model can ask about again, not a copy.

use serde_json::{json, Value};

use pet_kernel::ports::ToolError;

/// Refuses any argument at all: a listing takes none, and a silently ignored key would be a
/// question the model believes it asked.
pub fn no_arguments(tool: &str, arguments: &Value) -> Result<(), ToolError> {
    if let Some(object) = arguments.as_object() {
        if let Some(key) = object.keys().next() {
            return Err(ToolError::invalid_input(format!(
                "{tool}: `{key}` is not an argument of this tool; it takes no arguments"
            )));
        }
    }
    Ok(())
}

/// `uri`, required and non-empty.
pub fn uri(tool: &str, arguments: &Value) -> Result<String, ToolError> {
    if let Some(object) = arguments.as_object() {
        for key in object.keys() {
            if key != "uri" {
                return Err(ToolError::invalid_input(format!(
                    "{tool}: `{key}` is not an argument of this tool; it takes `uri`"
                )));
            }
        }
    }
    let uri = arguments
        .get("uri")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or_default();
    if uri.is_empty() {
        return Err(ToolError::invalid_input(format!(
            "{tool}: `uri` must be the resource address, as the server listed it"
        )));
    }
    Ok(uri.to_string())
}

/// Replaces every binary part with the facts that can be checked, keeping text parts as text.
pub fn render_read(result: &Value) -> Value {
    let mut contents: Vec<Value> = Vec::new();
    for part in result
        .get("contents")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let uri = part.get("uri").cloned().unwrap_or(Value::Null);
        let mime = part.get("mimeType").cloned().unwrap_or(Value::Null);
        match part.get("text").and_then(Value::as_str) {
            Some(text) => contents.push(json!({
                "uri": uri,
                "mimeType": mime,
                "kind": "text",
                "text": text,
            })),
            None => {
                let base64_chars = part
                    .get("blob")
                    .and_then(Value::as_str)
                    .map(|blob| blob.len())
                    .unwrap_or(0);
                contents.push(json!({
                    "uri": uri,
                    "mimeType": mime,
                    "kind": "binary",
                    "base64Chars": base64_chars,
                    "inlined": false,
                    "reason": "binary resource content is not inlined into the model context; \
                               the reference is the uri, and the bytes stay on the server",
                }));
            }
        }
    }
    json!({
        "contents": contents,
        "source": result.get("source").cloned().unwrap_or(Value::Null),
    })
}
