//! Typed schema IR: the single source every generated artifact is derived from.
//!
//! A contract is declared as a [`Node`] tree built with the builders in this
//! module. Nothing here embeds JSON text: the JSON Schema and the Python typed
//! stub are produced by walking this tree (`emit_json`, `emit_python`), so a
//! change to a contract is a change to Rust code that the compiler checks.
//!
//! Emission order is fixed by [`KEYWORD_ORDER`], independent of the order the
//! builder calls happen to run in, so regeneration is byte-stable.

use serde_json::Value;

/// The JSON Schema dialect every contract is written in.
pub const JSON_SCHEMA_2020_12: &str = "https://json-schema.org/draft/2020-12/schema";

/// Canonical keyword emission order.
///
/// Derived from the precedence graph of the accepted G1 contract files
/// (dominant order wins where the accepted files disagreed); it is a formatting
/// decision only, never a semantic one.
pub const KEYWORD_ORDER: &[&str] = &[
    "$schema",
    "$id",
    "title",
    "$ref",
    "type",
    "const",
    "enum",
    "format",
    "pattern",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "minItems",
    "maxItems",
    "uniqueItems",
    "prefixItems",
    "items",
    "contains",
    "additionalProperties",
    "required",
    "properties",
    "oneOf",
    "anyOf",
    "allOf",
    "not",
    "if",
    "then",
    "else",
    "description",
    "default",
    "$defs",
];

/// Primitive JSON types a schema node can declare.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TypeName {
    String,
    Integer,
    Number,
    Boolean,
    Object,
    Array,
    Null,
}

impl TypeName {
    pub fn as_str(self) -> &'static str {
        match self {
            TypeName::String => "string",
            TypeName::Integer => "integer",
            TypeName::Number => "number",
            TypeName::Boolean => "boolean",
            TypeName::Object => "object",
            TypeName::Array => "array",
            TypeName::Null => "null",
        }
    }
}

/// `additionalProperties` of an object node.
#[derive(Clone, Debug, PartialEq)]
pub enum AdditionalProperties {
    Deny,
    Allow,
    Schema(Box<Node>),
}

/// One schema node.
///
/// `None` on a keyword means "not declared"; the emitters only ever write the
/// keywords that were declared, so an emitted contract cannot invent
/// constraints the declaration did not state.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Node {
    /// Boolean schema (`true` / `false` as a whole node).
    pub boolean: Option<bool>,
    pub schema_uri: Option<String>,
    pub id: Option<String>,
    pub title: Option<String>,
    pub reference: Option<String>,
    pub ty: Vec<TypeName>,
    pub constant: Option<Value>,
    pub enumeration: Option<Vec<Value>>,
    pub format: Option<String>,
    pub pattern: Option<String>,
    pub min_length: Option<u64>,
    pub max_length: Option<u64>,
    pub minimum: Option<i64>,
    pub maximum: Option<i64>,
    pub min_items: Option<u64>,
    pub max_items: Option<u64>,
    pub unique_items: Option<bool>,
    pub prefix_items: Option<Vec<Node>>,
    pub items: Option<Box<Node>>,
    pub contains: Option<Box<Node>>,
    pub additional_properties: Option<AdditionalProperties>,
    pub required: Option<Vec<String>>,
    pub properties: Option<Vec<(String, Node)>>,
    pub one_of: Option<Vec<Node>>,
    pub any_of: Option<Vec<Node>>,
    pub all_of: Option<Vec<Node>>,
    pub not: Option<Box<Node>>,
    pub if_: Option<Box<Node>>,
    pub then_: Option<Box<Node>>,
    pub else_: Option<Box<Node>>,
    pub description: Option<String>,
    pub default: Option<Value>,
    pub defs: Option<Vec<(String, Node)>>,
}

impl Node {
    pub fn describe(mut self, text: &str) -> Self {
        self.description = Some(text.to_string());
        self
    }

    pub fn title(mut self, text: &str) -> Self {
        self.title = Some(text.to_string());
        self
    }

    pub fn schema_uri(mut self, uri: &str) -> Self {
        self.schema_uri = Some(uri.to_string());
        self
    }

    pub fn id(mut self, id: &str) -> Self {
        self.id = Some(id.to_string());
        self
    }

    /// Adds a declared type (no-op when it is already declared).
    pub fn typed(mut self, ty: TypeName) -> Self {
        if !self.ty.contains(&ty) {
            self.ty.push(ty);
        }
        self
    }

    /// `"type": [<declared type(s)>, "null"]`.
    pub fn nullable(self) -> Self {
        self.typed(TypeName::Null)
    }

    pub fn required<I, S>(mut self, names: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        self.required = Some(names.into_iter().map(Into::into).collect());
        self
    }

    /// `"additionalProperties": false`
    pub fn closed(mut self) -> Self {
        self.additional_properties = Some(AdditionalProperties::Deny);
        self
    }

    /// `"additionalProperties": <schema>`
    pub fn map_values(mut self, value: Node) -> Self {
        self.additional_properties = Some(AdditionalProperties::Schema(Box::new(value)));
        self
    }

    pub fn min_len(mut self, n: u64) -> Self {
        self.min_length = Some(n);
        self
    }

    pub fn max_len(mut self, n: u64) -> Self {
        self.max_length = Some(n);
        self
    }

    pub fn pattern(mut self, p: &str) -> Self {
        self.pattern = Some(p.to_string());
        self
    }

    pub fn format(mut self, f: &str) -> Self {
        self.format = Some(f.to_string());
        self
    }

    pub fn min(mut self, n: i64) -> Self {
        self.minimum = Some(n);
        self
    }

    pub fn max(mut self, n: i64) -> Self {
        self.maximum = Some(n);
        self
    }

    pub fn min_items(mut self, n: u64) -> Self {
        self.min_items = Some(n);
        self
    }

    pub fn max_items(mut self, n: u64) -> Self {
        self.max_items = Some(n);
        self
    }

    pub fn unique(mut self) -> Self {
        self.unique_items = Some(true);
        self
    }

    pub fn prefix_items(mut self, items: Vec<Node>) -> Self {
        self.prefix_items = Some(items);
        self
    }

    pub fn contains(mut self, item: Node) -> Self {
        self.contains = Some(Box::new(item));
        self
    }

    pub fn items(mut self, items: Node) -> Self {
        self.items = Some(Box::new(items));
        self
    }

    pub fn and_not(mut self, inner: Node) -> Self {
        self.not = Some(Box::new(inner));
        self
    }

    pub fn and_one_of(mut self, branches: Vec<Node>) -> Self {
        self.one_of = Some(branches);
        self
    }

    pub fn and_any_of(mut self, branches: Vec<Node>) -> Self {
        self.any_of = Some(branches);
        self
    }

    pub fn and_all_of(mut self, branches: Vec<Node>) -> Self {
        self.all_of = Some(branches);
        self
    }

    pub fn default_value(mut self, value: Value) -> Self {
        self.default = Some(value);
        self
    }

    pub fn default_str(mut self, value: &str) -> Self {
        self.default = Some(Value::String(value.to_string()));
        self
    }

    pub fn default_bool(mut self, value: bool) -> Self {
        self.default = Some(Value::Bool(value));
        self
    }

    pub fn default_int(mut self, value: i64) -> Self {
        self.default = Some(Value::from(value));
        self
    }

    /// `"else": <node>` on a node that already declares `if`/`then`.
    pub fn or_else(mut self, alternative: Node) -> Self {
        self.else_ = Some(Box::new(alternative));
        self
    }

    pub fn defs<I>(mut self, defs: I) -> Self
    where
        I: IntoIterator<Item = (&'static str, Node)>,
    {
        self.defs = Some(
            defs.into_iter()
                .map(|(name, node)| (name.to_string(), node))
                .collect(),
        );
        self
    }
}

fn props<I>(properties: I) -> Vec<(String, Node)>
where
    I: IntoIterator<Item = (&'static str, Node)>,
{
    properties
        .into_iter()
        .map(|(name, node)| (name.to_string(), node))
        .collect()
}

/// `{ "type": "string" }` plus whatever string keywords are attached.
pub fn string() -> Node {
    Node::default().typed(TypeName::String)
}

pub fn integer() -> Node {
    Node::default().typed(TypeName::Integer)
}

pub fn number() -> Node {
    Node::default().typed(TypeName::Number)
}

pub fn boolean() -> Node {
    Node::default().typed(TypeName::Boolean)
}

pub fn null_type() -> Node {
    Node::default().typed(TypeName::Null)
}

/// A boolean schema: `true` accepts anything, `false` accepts nothing.
pub fn bool_schema(value: bool) -> Node {
    Node {
        boolean: Some(value),
        ..Node::default()
    }
}

/// `{ "type": "object" }` without declared properties.
pub fn object_bare() -> Node {
    Node::default().typed(TypeName::Object)
}

/// `{ "type": "array" }` without declared items.
pub fn array_bare() -> Node {
    Node::default().typed(TypeName::Array)
}

/// `{ "required": [...] }` without properties — the conditional form.
pub fn requires<I, S>(names: I) -> Node
where
    I: IntoIterator<Item = S>,
    S: Into<String>,
{
    Node::default().required(names)
}

/// `{ "type": "object", "properties": {...} }`
pub fn object<I>(properties: I) -> Node
where
    I: IntoIterator<Item = (&'static str, Node)>,
{
    Node {
        ty: vec![TypeName::Object],
        properties: Some(props(properties)),
        ..Node::default()
    }
}

/// `{ "properties": {...} }` without a declared type — the form the accepted
/// contracts use inside `if` / `then` conditionals.
pub fn properties_only<I>(properties: I) -> Node
where
    I: IntoIterator<Item = (&'static str, Node)>,
{
    Node {
        properties: Some(props(properties)),
        ..Node::default()
    }
}

/// `{ "type": "array", "items": <node> }`
pub fn array_of(items: Node) -> Node {
    Node {
        ty: vec![TypeName::Array],
        items: Some(Box::new(items)),
        ..Node::default()
    }
}

/// `{ "prefixItems": [...] }` (no declared type, as accepted).
pub fn tuple_of(items: Vec<Node>) -> Node {
    Node {
        prefix_items: Some(items),
        ..Node::default()
    }
}

pub fn const_str(value: &str) -> Node {
    Node {
        constant: Some(Value::String(value.to_string())),
        ..Node::default()
    }
}

pub fn const_bool(value: bool) -> Node {
    Node {
        constant: Some(Value::Bool(value)),
        ..Node::default()
    }
}

pub fn const_int(value: i64) -> Node {
    Node {
        constant: Some(Value::from(value)),
        ..Node::default()
    }
}

pub fn enum_strs(values: &[&str]) -> Node {
    Node {
        enumeration: Some(
            values
                .iter()
                .map(|v| Value::String((*v).to_string()))
                .collect(),
        ),
        ..Node::default()
    }
}

/// `{ "type": "string", "enum": [...] }`
pub fn string_enum(values: &[&str]) -> Node {
    enum_strs(values).typed(TypeName::String)
}

pub fn enum_ints(values: &[i64]) -> Node {
    Node {
        enumeration: Some(values.iter().map(|v| Value::from(*v)).collect()),
        ..Node::default()
    }
}

/// `{ "$ref": "#/$defs/<name>" }`
pub fn def_ref(name: &str) -> Node {
    Node {
        reference: Some(format!("#/$defs/{name}")),
        ..Node::default()
    }
}

/// `{ "$ref": "<path>" }` for anything that is not a local `$defs` entry.
pub fn ref_path(path: &str) -> Node {
    Node {
        reference: Some(path.to_string()),
        ..Node::default()
    }
}

pub fn one_of(branches: Vec<Node>) -> Node {
    Node {
        one_of: Some(branches),
        ..Node::default()
    }
}

pub fn any_of(branches: Vec<Node>) -> Node {
    Node {
        any_of: Some(branches),
        ..Node::default()
    }
}

pub fn all_of(branches: Vec<Node>) -> Node {
    Node {
        all_of: Some(branches),
        ..Node::default()
    }
}

pub fn not_(inner: Node) -> Node {
    Node {
        not: Some(Box::new(inner)),
        ..Node::default()
    }
}

/// `{ "if": <cond>, "then": <consequence> }`
pub fn when(cond: Node, consequence: Node) -> Node {
    Node {
        if_: Some(Box::new(cond)),
        then_: Some(Box::new(consequence)),
        ..Node::default()
    }
}

/// Root of a contract document: `$schema` + `$id` + `title` + body + `$defs`.
pub fn document(schema_id: &str, title: &str, body: Node, defs: Vec<(&'static str, Node)>) -> Node {
    body.schema_uri(JSON_SCHEMA_2020_12)
        .id(schema_id)
        .title(title)
        .defs(defs)
}
