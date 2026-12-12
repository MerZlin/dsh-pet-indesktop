//! Python typed-stub emission: IR tree -> `petcore/harness_client/types.py`.
//!
//! The stub carries *shape* only: TypedDict classes for closed objects,
//! `Literal` for `const`/`enum`, unions for `oneOf`/`anyOf`, and `NotRequired`
//! for non-required members. Patterns, ranges, formats and `if`/`then`
//! refinements stay runtime validation obligations (ARCHITECTURE §4 rule 1), so
//! the stub never pretends to enforce them.

use crate::schema::{AdditionalProperties, Node, TypeName};

/// Names the stub module uses, collected before rendering so that rendering
/// order never leaks into the output.
#[derive(Default)]
struct Module {
    classes: Vec<(String, Class)>,
    aliases: Vec<(String, String)>,
    /// Canonical target name for every `$defs` entry, by entry name.
    def_names: Vec<(String, String)>,
}

struct Class {
    doc: Option<String>,
    fields: Vec<Field>,
}

struct Field {
    name: String,
    ty: String,
    required: bool,
    doc: Option<String>,
}

/// PascalCase for Python class names; keeps digits, drops separators.
pub fn pascal(text: &str) -> String {
    let mut out = String::new();
    let mut upper_next = true;
    for ch in text.chars() {
        if ch.is_ascii_alphanumeric() {
            if upper_next {
                out.extend(ch.to_uppercase());
                upper_next = false;
            } else {
                out.push(ch);
            }
        } else {
            upper_next = true;
        }
    }
    if out.is_empty() {
        out.push_str("Value");
    }
    if out.chars().next().is_some_and(|c| c.is_ascii_digit()) {
        out.insert(0, 'N');
    }
    out
}

/// Python 3 keywords: a TypedDict field may not use them in class syntax.
const PYTHON_KEYWORDS: &[&str] = &[
    "False", "None", "True", "and", "as", "assert", "async", "await", "break", "class", "continue",
    "def", "del", "elif", "else", "except", "finally", "for", "from", "global", "if", "import",
    "in", "is", "lambda", "nonlocal", "not", "or", "pass", "raise", "return", "try", "while",
    "with", "yield",
];

/// True when the JSON key can be written as a class-body annotation name.
fn usable_field_name(name: &str) -> bool {
    !PYTHON_KEYWORDS.contains(&name)
        && name
            .chars()
            .next()
            .is_some_and(|first| first.is_ascii_alphabetic() || first == '_')
        && name
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || ch == '_')
}

/// Renders the members of one TypedDict in class form or functional form.
fn write_fields(out: &mut String, fields: &[Field], class_form: bool) {
    for field in fields {
        if let Some(doc) = &field.doc {
            let short = doc.replace('\n', " ");
            let pad = if class_form { "    " } else { "        " };
            out.push_str(&format!("{pad}# {short}\n"));
        }
        let ty = if field.required {
            field.ty.clone()
        } else {
            format!("NotRequired[{}]", field.ty)
        };
        if class_form {
            out.push_str(&format!("    {}: {}\n", field.name, ty));
        } else {
            // The functional form evaluates its map at definition time, so the
            // annotation is written as a forward-reference string.
            out.push_str(&format!(
                "        \"{}\": \"{}\",\n",
                field.name,
                ty.replace('\\', "\\\\").replace('"', "\\\"")
            ));
        }
    }
}

fn contract_prefix(contract_id: &str) -> String {
    pascal(contract_id)
}

fn literal_value(value: &serde_json::Value) -> String {
    match value {
        serde_json::Value::String(s) => {
            format!("\"{}\"", s.replace('\\', "\\\\").replace('"', "\\\""))
        }
        serde_json::Value::Bool(b) => {
            if *b {
                "True".into()
            } else {
                "False".into()
            }
        }
        serde_json::Value::Number(n) => n.to_string(),
        other => serde_json::to_string(other).unwrap_or_else(|_| "None".into()),
    }
}

fn literal_of(values: &[serde_json::Value]) -> String {
    let parts: Vec<String> = values.iter().map(literal_value).collect();
    format!("Literal[{}]", parts.join(", "))
}

struct Emitter<'a> {
    prefix: String,
    module: Module,
    def_nodes: &'a [(String, Node)],
}

impl<'a> Emitter<'a> {
    fn new(prefix: String, def_nodes: &'a [(String, Node)]) -> Self {
        Self {
            prefix,
            module: Module::default(),
            def_nodes,
        }
    }

    fn def_name(&self, def: &str) -> Option<String> {
        self.module
            .def_names
            .iter()
            .find(|(name, _)| name == def)
            .map(|(_, target)| target.clone())
    }

    /// Registers (or reuses) a named class for an object-shaped node.
    fn register_class(&mut self, name: String, node: &Node) -> String {
        if self.class_known(&name) {
            return name;
        }
        // Reserve the name before descending so recursive shapes terminate.
        self.module.classes.push((
            name.clone(),
            Class {
                doc: node.description.clone(),
                fields: Vec::new(),
            },
        ));
        let properties = node.properties.clone().unwrap_or_default();
        let required: Vec<String> = node.required.clone().unwrap_or_default();
        let mut fields = Vec::new();
        for (prop_name, prop_node) in properties {
            let hint = format!("{name}{}", pascal(&prop_name));
            let ty = self.py_type(&prop_node, &hint);
            fields.push(Field {
                name: prop_name.clone(),
                ty,
                required: required.iter().any(|r| r == &prop_name),
                doc: prop_node.description.clone(),
            });
        }
        if let Some(slot) = self.module.classes.iter_mut().find(|(n, _)| n == &name) {
            slot.1.fields = fields;
        }
        name
    }

    fn class_known(&self, name: &str) -> bool {
        self.module.classes.iter().any(|(n, _)| n == name)
            || self.module.aliases.iter().any(|(n, _)| n == name)
    }

    fn register_alias(&mut self, name: String, target: String) -> String {
        if !self.class_known(&name) {
            self.module.aliases.push((name.clone(), target));
        }
        name
    }

    fn py_type(&mut self, node: &Node, hint: &str) -> String {
        if let Some(reference) = &node.reference {
            let prefix = "#/$defs/";
            if let Some(def) = reference.strip_prefix(prefix) {
                if let Some(name) = self.def_name(def) {
                    return name;
                }
            }
            return "Any".to_string();
        }
        if let Some(constant) = &node.constant {
            return literal_of(std::slice::from_ref(constant));
        }
        if let Some(values) = &node.enumeration {
            return literal_of(values);
        }
        if let Some(branches) = node.one_of.as_ref().or(node.any_of.as_ref()) {
            let mut parts: Vec<String> = Vec::new();
            for (index, branch) in branches.iter().enumerate() {
                let part = self.py_type(branch, &format!("{hint}Branch{index}"));
                if !parts.contains(&part) {
                    parts.push(part);
                }
            }
            if parts.len() == 1 {
                return parts.remove(0);
            }
            return parts.join(" | ");
        }
        if node.ty.is_empty() {
            if node.properties.is_some() {
                return self.register_class(hint.to_string(), node);
            }
            return "Any".to_string();
        }

        let has_null = node.ty.contains(&TypeName::Null);
        let mut parts: Vec<String> = Vec::new();
        for ty in &node.ty {
            let part = match ty {
                TypeName::Null => continue,
                TypeName::String => "str".to_string(),
                TypeName::Integer => "int".to_string(),
                TypeName::Number => "float".to_string(),
                TypeName::Boolean => "bool".to_string(),
                TypeName::Object => self.object_type(node, hint),
                TypeName::Array => self.array_type(node, hint),
            };
            if !parts.contains(&part) {
                parts.push(part);
            }
        }
        if has_null {
            if parts.is_empty() {
                return "None".to_string();
            }
            return parts
                .into_iter()
                .map(|part| {
                    if part.contains(' ') {
                        format!("({part})")
                    } else {
                        part
                    }
                })
                .collect::<Vec<_>>()
                .join(" | ")
                + " | None";
        }
        if parts.is_empty() {
            return "Any".to_string();
        }
        parts.join(" | ")
    }

    fn object_type(&mut self, node: &Node, hint: &str) -> String {
        if node.properties.is_some() {
            return self.register_class(hint.to_string(), node);
        }
        match &node.additional_properties {
            Some(AdditionalProperties::Schema(value)) => {
                let inner = self.py_type(value, &format!("{hint}Value"));
                format!("dict[str, {inner}]")
            }
            _ => "dict[str, Any]".to_string(),
        }
    }

    fn array_type(&mut self, node: &Node, hint: &str) -> String {
        match &node.items {
            Some(items) => {
                let inner = self.py_type(items, &format!("{hint}Item"));
                format!("list[{inner}]")
            }
            None => "list[Any]".to_string(),
        }
    }

    /// Phase 1: name every `$defs` entry so refs resolve.
    fn name_defs(&mut self) {
        for (def_name, _def_node) in self.def_nodes.iter().cloned() {
            let name = format!("{}{}", self.prefix, pascal(&def_name));
            self.module.def_names.push((def_name, name));
        }
    }
}

/// Renders one contract's section of the stub module.
pub fn emit_contract_section(contract_id: &str, node: &Node) -> String {
    let prefix = contract_prefix(contract_id);
    let defs: Vec<(String, Node)> = node.defs.clone().unwrap_or_default();
    let mut emitter = Emitter::new(prefix.clone(), &defs);
    emitter.name_defs();

    // Root first, then defs, so that generated names follow the document order.
    let root_hint = format!("{prefix}Root");
    let root_node = node.clone().defs(Vec::<(&'static str, Node)>::new());
    let root_ty = emitter.py_type(&root_node, &root_hint);

    for (def_name, def_node) in defs.clone() {
        let name = emitter
            .def_name(&def_name)
            .expect("every def was named in phase 1");
        let ty = emitter.py_type(&def_node, &name);
        if ty != name {
            emitter.register_alias(name, ty);
        } else if !emitter.class_known(&name) {
            // A structural node that the type mapper could not name: fall back
            // to a dict-shaped alias instead of inventing a class.
            emitter.register_alias(name, "dict[str, Any]".to_string());
        }
    }

    let root_name = format!("{prefix}Root");
    if root_ty != root_name {
        emitter.register_alias(root_name, root_ty);
    }
    emitter.emit_text(contract_id, node)
}

impl Emitter<'_> {
    fn emit_text(self, contract_id: &str, node: &Node) -> String {
        let title = node.title.clone().unwrap_or_default();
        let mut out = String::new();
        out.push_str(&format!("\n\n# --- {contract_id}: {title} ---\n"));

        let class_form = |class: &Class| {
            class
                .fields
                .iter()
                .all(|field| usable_field_name(&field.name))
        };

        for (name, class) in &self.module.classes {
            if !class_form(class) {
                continue;
            }
            let doc_text = class
                .doc
                .as_ref()
                .map(|doc| doc.replace('\\', "\\\\").replace('"', "\\\""));
            out.push_str(&format!("\n\nclass {name}(TypedDict):\n"));
            if let Some(doc) = &doc_text {
                out.push_str(&format!("    \"\"\"{doc}\"\"\"\n"));
            }
            if class.fields.is_empty() {
                out.push_str("    pass\n");
                continue;
            }
            write_fields(&mut out, &class.fields, true);
        }

        let aliases = self.order_aliases();
        for (name, target) in aliases {
            out.push_str(&format!("\n\n{name}: TypeAlias = {target}\n"));
        }

        // A JSON key that is a Python keyword cannot be a class-body annotation,
        // and the functional form evaluates its member map immediately, so these
        // come last and quote every annotation.
        for (name, class) in &self.module.classes {
            if class_form(class) {
                continue;
            }
            if let Some(doc) = &class.doc {
                let doc_text = doc.replace('\\', "\\\\").replace('"', "\\\"");
                out.push_str(&format!("\n\n# {doc_text}\n"));
            }
            out.push_str(&format!(
                "\n\n{name} = TypedDict(\n    \"{name}\",\n    {{\n"
            ));
            write_fields(&mut out, &class.fields, false);
            out.push_str("    },\n)\n");
        }
        out
    }

    /// Aliases are evaluated at import time, so their dependencies must already
    /// exist. Emit in dependency order (cycles cannot be expressed).*
    fn order_aliases(&self) -> Vec<(String, String)> {
        let mut remaining: Vec<(String, String)> = self.module.aliases.clone();
        let mut emitted: Vec<(String, String)> = Vec::new();
        let mut known: Vec<String> = self.module.classes.iter().map(|(n, _)| n.clone()).collect();
        loop {
            let mut progressed = false;
            let mut next: Vec<(String, String)> = Vec::new();
            for (name, target) in remaining {
                let deps_ready = self
                    .module
                    .aliases
                    .iter()
                    .filter(|(alias, _)| alias != &name)
                    .filter(|(alias, _)| {
                        target
                            .split(|c: char| !c.is_ascii_alphanumeric() && c != '_')
                            .any(|token| token == alias)
                    })
                    .all(|(alias, _)| known.contains(alias));
                if deps_ready {
                    known.push(name.clone());
                    emitted.push((name, target));
                    progressed = true;
                } else {
                    next.push((name, target));
                }
            }
            remaining = next;
            if remaining.is_empty() {
                break;
            }
            if !progressed {
                // No dependency order exists; keep document order and let Python
                // report the truth at import time rather than silently dropping.
                emitted.extend(remaining);
                break;
            }
        }
        emitted
    }
}
