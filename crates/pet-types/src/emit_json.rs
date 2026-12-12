//! JSON emission: IR tree -> JSON Schema text.
//!
//! Two representations are produced from the same tree:
//!
//! * [`emit`] — the committed artifact text. Deterministic formatting: a node
//!   whose single-line form fits the line budget stays on one line, otherwise
//!   its children are expanded. Keyword order comes from
//!   [`crate::schema::KEYWORD_ORDER`], never from builder call order.
//! * [`canonicalize`] — order-independent semantic form (object keys sorted,
//!   no insignificant whitespace) used for digests and for comparing an
//!   emitted document against an accepted one.

use serde_json::{Map, Value};

use crate::schema::{AdditionalProperties, Node, KEYWORD_ORDER};

/// Line budget for the "keep this node on one line" decision.
pub const LINE_WIDTH: usize = 100;

#[derive(Clone, Debug, PartialEq)]
pub enum JVal {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Str(String),
    Arr(Vec<JVal>),
    Obj(Vec<(String, JVal)>),
}

impl JVal {
    fn inline(&self) -> String {
        let mut out = String::new();
        self.write_inline(&mut out);
        out
    }

    fn write_inline(&self, out: &mut String) {
        match self {
            JVal::Null => out.push_str("null"),
            JVal::Bool(true) => out.push_str("true"),
            JVal::Bool(false) => out.push_str("false"),
            JVal::Int(n) => out.push_str(&n.to_string()),
            JVal::Float(f) => out.push_str(&format_float(*f)),
            JVal::Str(s) => write_escaped(out, s),
            JVal::Arr(items) => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    item.write_inline(out);
                }
                out.push(']');
            }
            JVal::Obj(entries) => {
                out.push('{');
                for (i, (key, value)) in entries.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    write_escaped(out, key);
                    out.push_str(": ");
                    value.write_inline(out);
                }
                out.push('}');
            }
        }
    }

    fn is_scalar(&self) -> bool {
        !matches!(self, JVal::Arr(_) | JVal::Obj(_))
    }

    fn is_empty_container(&self) -> bool {
        match self {
            JVal::Arr(items) => items.is_empty(),
            JVal::Obj(entries) => entries.is_empty(),
            _ => false,
        }
    }

    fn to_value(&self) -> Value {
        match self {
            JVal::Null => Value::Null,
            JVal::Bool(b) => Value::Bool(*b),
            JVal::Int(n) => Value::from(*n),
            JVal::Float(f) => Value::from(*f),
            JVal::Str(s) => Value::String(s.clone()),
            JVal::Arr(items) => Value::Array(items.iter().map(JVal::to_value).collect()),
            JVal::Obj(entries) => {
                let mut map = Map::new();
                for (key, value) in entries {
                    map.insert(key.clone(), value.to_value());
                }
                Value::Object(map)
            }
        }
    }
}

fn format_float(f: f64) -> String {
    f.to_string()
}

fn write_escaped(out: &mut String, text: &str) {
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
}

fn keyword_rank(key: &str) -> usize {
    KEYWORD_ORDER
        .iter()
        .position(|candidate| *candidate == key)
        .unwrap_or_else(|| panic!("unregistered schema keyword {key:?}: add it to KEYWORD_ORDER"))
}

fn push_keyword(entries: &mut Vec<(String, JVal)>, key: &str, value: JVal) {
    entries.push((key.to_string(), value));
    entries.sort_by_key(|(name, _)| keyword_rank(name));
}

fn json_to_jval(value: &Value) -> JVal {
    match value {
        Value::Null => JVal::Null,
        Value::Bool(b) => JVal::Bool(*b),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                JVal::Int(i)
            } else {
                JVal::Float(n.as_f64().unwrap_or(0.0))
            }
        }
        Value::String(s) => JVal::Str(s.clone()),
        Value::Array(items) => JVal::Arr(items.iter().map(json_to_jval).collect()),
        Value::Object(map) => JVal::Obj(
            map.iter()
                .map(|(key, value)| (key.clone(), json_to_jval(value)))
                .collect(),
        ),
    }
}

/// IR node -> JSON value tree, keywords in canonical order.
pub fn node_to_jval(node: &Node) -> JVal {
    if let Some(flag) = node.boolean {
        return JVal::Bool(flag);
    }
    let mut entries: Vec<(String, JVal)> = Vec::new();

    if let Some(uri) = &node.schema_uri {
        push_keyword(&mut entries, "$schema", JVal::Str(uri.clone()));
    }
    if let Some(id) = &node.id {
        push_keyword(&mut entries, "$id", JVal::Str(id.clone()));
    }
    if let Some(title) = &node.title {
        push_keyword(&mut entries, "title", JVal::Str(title.clone()));
    }
    if let Some(reference) = &node.reference {
        push_keyword(&mut entries, "$ref", JVal::Str(reference.clone()));
    }
    if !node.ty.is_empty() {
        let value = if node.ty.len() == 1 {
            JVal::Str(node.ty[0].as_str().to_string())
        } else {
            JVal::Arr(
                node.ty
                    .iter()
                    .map(|ty| JVal::Str(ty.as_str().to_string()))
                    .collect(),
            )
        };
        push_keyword(&mut entries, "type", value);
    }
    if let Some(constant) = &node.constant {
        push_keyword(&mut entries, "const", json_to_jval(constant));
    }
    if let Some(values) = &node.enumeration {
        push_keyword(
            &mut entries,
            "enum",
            JVal::Arr(values.iter().map(json_to_jval).collect()),
        );
    }
    if let Some(format) = &node.format {
        push_keyword(&mut entries, "format", JVal::Str(format.clone()));
    }
    if let Some(pattern) = &node.pattern {
        push_keyword(&mut entries, "pattern", JVal::Str(pattern.clone()));
    }
    if let Some(n) = node.min_length {
        push_keyword(&mut entries, "minLength", JVal::Int(n as i64));
    }
    if let Some(n) = node.max_length {
        push_keyword(&mut entries, "maxLength", JVal::Int(n as i64));
    }
    if let Some(n) = node.minimum {
        push_keyword(&mut entries, "minimum", JVal::Int(n));
    }
    if let Some(n) = node.maximum {
        push_keyword(&mut entries, "maximum", JVal::Int(n));
    }
    if let Some(n) = node.min_items {
        push_keyword(&mut entries, "minItems", JVal::Int(n as i64));
    }
    if let Some(n) = node.max_items {
        push_keyword(&mut entries, "maxItems", JVal::Int(n as i64));
    }
    if let Some(unique) = node.unique_items {
        push_keyword(&mut entries, "uniqueItems", JVal::Bool(unique));
    }
    if let Some(items) = &node.prefix_items {
        push_keyword(
            &mut entries,
            "prefixItems",
            JVal::Arr(items.iter().map(node_to_jval).collect()),
        );
    }
    if let Some(items) = &node.items {
        push_keyword(&mut entries, "items", node_to_jval(items));
    }
    if let Some(item) = &node.contains {
        push_keyword(&mut entries, "contains", node_to_jval(item));
    }
    if let Some(additional) = &node.additional_properties {
        let value = match additional {
            AdditionalProperties::Deny => JVal::Bool(false),
            AdditionalProperties::Allow => JVal::Bool(true),
            AdditionalProperties::Schema(schema) => node_to_jval(schema),
        };
        push_keyword(&mut entries, "additionalProperties", value);
    }
    if let Some(required) = &node.required {
        push_keyword(
            &mut entries,
            "required",
            JVal::Arr(
                required
                    .iter()
                    .map(|name| JVal::Str(name.clone()))
                    .collect(),
            ),
        );
    }
    if let Some(properties) = &node.properties {
        push_keyword(
            &mut entries,
            "properties",
            JVal::Obj(
                properties
                    .iter()
                    .map(|(name, child)| (name.clone(), node_to_jval(child)))
                    .collect(),
            ),
        );
    }
    if let Some(branches) = &node.one_of {
        push_keyword(
            &mut entries,
            "oneOf",
            JVal::Arr(branches.iter().map(node_to_jval).collect()),
        );
    }
    if let Some(branches) = &node.any_of {
        push_keyword(
            &mut entries,
            "anyOf",
            JVal::Arr(branches.iter().map(node_to_jval).collect()),
        );
    }
    if let Some(branches) = &node.all_of {
        push_keyword(
            &mut entries,
            "allOf",
            JVal::Arr(branches.iter().map(node_to_jval).collect()),
        );
    }
    if let Some(inner) = &node.not {
        push_keyword(&mut entries, "not", node_to_jval(inner));
    }
    if let Some(cond) = &node.if_ {
        push_keyword(&mut entries, "if", node_to_jval(cond));
    }
    if let Some(consequence) = &node.then_ {
        push_keyword(&mut entries, "then", node_to_jval(consequence));
    }
    if let Some(alternative) = &node.else_ {
        push_keyword(&mut entries, "else", node_to_jval(alternative));
    }
    if let Some(text) = &node.description {
        push_keyword(&mut entries, "description", JVal::Str(text.clone()));
    }
    if let Some(value) = &node.default {
        push_keyword(&mut entries, "default", json_to_jval(value));
    }
    if let Some(defs) = &node.defs {
        push_keyword(
            &mut entries,
            "$defs",
            JVal::Obj(
                defs.iter()
                    .map(|(name, child)| (name.clone(), node_to_jval(child)))
                    .collect(),
            ),
        );
    }

    JVal::Obj(entries)
}

fn write_pretty(value: &JVal, indent: usize, prefix: usize, out: &mut String) {
    if value.is_scalar() || value.is_empty_container() {
        value.write_inline(out);
        return;
    }

    let inline = value.inline();
    if indent + prefix + inline.len() <= LINE_WIDTH {
        out.push_str(&inline);
        return;
    }

    match value {
        JVal::Obj(entries) => {
            out.push_str("{\n");
            for (index, (key, child)) in entries.iter().enumerate() {
                out.push_str(&" ".repeat(indent + 2));
                write_escaped(out, key);
                out.push_str(": ");
                write_pretty(child, indent + 2, key.chars().count() + 4, out);
                if index + 1 < entries.len() {
                    out.push(',');
                }
                out.push('\n');
            }
            out.push_str(&" ".repeat(indent));
            out.push('}');
        }
        JVal::Arr(items) => {
            out.push_str("[\n");
            for (index, child) in items.iter().enumerate() {
                out.push_str(&" ".repeat(indent + 2));
                write_pretty(child, indent + 2, 0, out);
                if index + 1 < items.len() {
                    out.push(',');
                }
                out.push('\n');
            }
            out.push_str(&" ".repeat(indent));
            out.push(']');
        }
        _ => unreachable!("containers handled above"),
    }
}

/// The committed artifact text (LF line endings, single trailing newline).
pub fn emit(node: &Node) -> String {
    let value = node_to_jval(node);
    let mut out = String::new();
    write_pretty(&value, 0, 0, &mut out);
    out.push('\n');
    out
}

/// Order-independent semantic form: object keys sorted, no whitespace.
pub fn canonicalize(node: &Node) -> String {
    serde_json::to_string(&node_to_jval(node).to_value()).expect("schema tree serializes")
}

/// Canonical form of an already-parsed JSON document.
pub fn canonicalize_value(value: &Value) -> String {
    serde_json::to_string(value).expect("parsed JSON serializes")
}
