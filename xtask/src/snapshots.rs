use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use pet_harness::{Harness, HarnessConfig, HOST_CONTEXT_VERSION};
use pet_kernel::memory::{MemoryKind, MemoryOrigin};
use pet_kernel::ports::{PermissionMode, ProviderRequest, Role};
use pet_kernel::CancelToken;
use pet_loop::TurnControl;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::memory::{
    MemoryDraft, MemoryMutation, MemoryMutationOutcome, MemoryOperation, MemoryScope,
};
use serde_json::{json, Value};

use crate::{read_text, Finding, Plan, Roots};

pub(crate) const SYSTEM_PROMPT: &str = "system-prompt.expected.md";
const TOOL_SCHEMAS: &str = "tool-schemas.expected.json";
const REFRESH: &str = "cargo run -p xtask -- snapshots --write";
const WORKSPACE: &str = "/snapshot/workspace";

struct FixtureStore(PathBuf);

impl FixtureStore {
    fn create() -> Result<Self, String> {
        let name = pet_harness::fresh_instance_id().replace(':', "-");
        let path = std::env::temp_dir().join(format!("pet-xtask-snapshots-{name}"));
        fs::create_dir(&path).map_err(|error| format!("{}: {error}", path.display()))?;
        Ok(Self(path))
    }
}

impl Drop for FixtureStore {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn seed_memory(harness: &Harness) -> Result<(), String> {
    let profile = harness.store().profile_id().to_string();
    let outcome = harness
        .store()
        .memory_mutate(MemoryMutation {
            mutation_id: "mutation:snapshot".into(),
            user_profile_id: profile.clone(),
            expected_revision: None,
            operation: MemoryOperation::Add,
            draft: Some(MemoryDraft {
                scope: MemoryScope::User,
                scope_id: profile,
                kind: MemoryKind::Preference,
                text: "The user prefers concise replies.".into(),
                origin: MemoryOrigin::ExplicitUser,
                source_refs: vec![],
                subject_key: None,
                predicate_key: None,
                valid_from: None,
                valid_until: None,
                pinned: false,
                observed_at: Some("2026-01-01T00:00:00.000Z".into()),
                source_digest: None,
                source_path: None,
            }),
        })
        .map_err(|error| error.to_string())?;
    match outcome {
        MemoryMutationOutcome::Applied(_) => Ok(()),
        other => Err(format!("snapshot memory was not applied: {other:?}")),
    }
}

async fn capture(store: &Path) -> Result<ProviderRequest, String> {
    let workspace = store.join("workspace");
    fs::create_dir(&workspace).map_err(|error| format!("{}: {error}", workspace.display()))?;
    let mut config = HarnessConfig::new(store.join("store"), &workspace);
    config.workspace_id = "workspace:snapshot".into();
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.environment_tail = false;
    config.host_tools = Some(
        json!({"webSearch": {
            "backend": "bing", "via": "host", "hostCommand": ["snapshot-unused"]
        }})
        .to_string(),
    );

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("ok"),
    ])));
    let harness = Harness::open(config)
        .map_err(|error| error.to_string())?
        .with_provider(provider.clone());
    seed_memory(&harness)?;
    let request = json!({"text": "Reply with ok.", "context": {
        "version": HOST_CONTEXT_VERSION, "system": "Snapshot host rules."
    }});
    harness
        .run_once(
            harness.instance_identity().with_turn("turn:snapshot"),
            "submission:snapshot",
            &request,
            TurnControl::headless(CancelToken::new()),
        )
        .await?;
    let mut requests = provider.requests();
    if requests.len() != 1 {
        return Err(format!(
            "expected one model request, captured {}",
            requests.len()
        ));
    }
    Ok(requests.remove(0))
}

fn validate_tool_schemas(tools: &[Value]) -> Result<(), String> {
    let mut problems = Vec::new();
    for (index, tool) in tools.iter().enumerate() {
        let name = tool["name"].as_str().unwrap_or("unnamed");
        if tool["parameters"]["type"].as_str() != Some("object") {
            problems.push(format!(
                "tool #{index} ({name})/parameters: root requires type=object"
            ));
        }
        validate_schema_node(
            &tool["parameters"],
            &format!("tool #{index} ({name})/parameters"),
            &mut problems,
        );
    }
    if problems.is_empty() {
        Ok(())
    } else {
        Err(format!(
            "tool schemas are not accepted by the strict provider subset: {}",
            problems.join("; ")
        ))
    }
}

fn validate_schema_node(schema: &Value, path: &str, problems: &mut Vec<String>) {
    let Some(object) = schema.as_object() else {
        return;
    };
    for (key, expected) in [("properties", "object"), ("items", "array")] {
        if object.contains_key(key) && object.get("type").and_then(Value::as_str) != Some(expected)
        {
            problems.push(format!("{path}: {key} requires type={expected}"));
        }
    }
    if object.contains_key("enum") && !object.contains_key("type") {
        problems.push(format!("{path}: enum requires an explicit type"));
    }
    for (key, value) in object {
        match key.as_str() {
            "properties" => {
                if let Some(properties) = value.as_object() {
                    for (name, property) in properties {
                        validate_schema_node(
                            property,
                            &format!("{path}/properties/{name}"),
                            problems,
                        );
                    }
                }
            }
            "items" | "if" | "then" | "else" | "not" | "additionalProperties" => {
                validate_schema_node(value, &format!("{path}/{key}"), problems);
            }
            "allOf" | "anyOf" | "oneOf" => {
                if let Some(branches) = value.as_array() {
                    for (index, branch) in branches.iter().enumerate() {
                        validate_schema_node(branch, &format!("{path}/{key}/{index}"), problems);
                    }
                }
            }
            _ => {}
        }
    }
}

pub fn plan(roots: &Roots) -> Result<Plan, String> {
    let store = FixtureStore::create()?;
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|error| error.to_string())?;
    let mut request = runtime.block_on(capture(&store.0))?;
    request
        .tools
        .sort_by(|left, right| left.name.cmp(&right.name));
    let tool_values = serde_json::to_value(&request.tools).map_err(|error| error.to_string())?;
    let tools = tool_values
        .as_array()
        .ok_or("tool declaration is not an array")?;
    validate_tool_schemas(tools)?;
    let schemas =
        serde_json::to_string_pretty(&request.tools).map_err(|error| error.to_string())?;
    let mut system = request
        .messages
        .iter()
        .filter(|message| message.role == Role::System);
    let prompt = system
        .next()
        .ok_or("the captured request has no system message")?;
    if system.next().is_some() {
        return Err("the captured request has more than one system message".into());
    }
    let local_workspace = pet_kernel::paths::display_path(&store.0.join("workspace"));
    let prompt = prompt.text.replace(&local_workspace, WORKSPACE);
    Ok(Plan {
        files: vec![
            (
                roots.contracts_dir().join(TOOL_SCHEMAS),
                format!("{schemas}\n"),
            ),
            (roots.contracts_dir().join(SYSTEM_PROMPT), prompt),
        ],
    })
}

pub(crate) fn check(roots: &Roots, findings: &mut Vec<Finding>) {
    let plan = match plan(roots) {
        Ok(plan) => plan,
        Err(error) => {
            findings.push(Finding::error("snapshot-capture-failed", error));
            return;
        }
    };
    for (path, current) in plan.files {
        let expected = match read_text(&path) {
            Ok(expected) => expected,
            Err(error) => {
                findings.push(Finding::error(
                    "snapshot-unreadable",
                    format!("{error}; run `{REFRESH}`"),
                ));
                continue;
            }
        };
        let expected = crate::canonical_text(&expected);
        if expected == current {
            continue;
        }
        let detail = if path.ends_with(TOOL_SCHEMAS) {
            format!(": {}", tool_difference(&expected, &current))
        } else {
            let (line, expected, current) = changed_line(&expected, &current);
            format!(":{line}: expected {expected:?}; current {current:?}")
        };
        findings.push(Finding::error(
            "model-snapshot-drift",
            format!(
                "{}{detail}; review the change, then run `{REFRESH}`",
                path.display()
            ),
        ));
    }
}

fn tools_by_name(tools: &[Value]) -> Result<BTreeMap<&str, &Value>, String> {
    let mut names = BTreeMap::new();
    for (index, tool) in tools.iter().enumerate() {
        let name = tool["name"]
            .as_str()
            .ok_or_else(|| format!("tool #{index}/name: missing or not a string"))?;
        if names.insert(name, tool).is_some() {
            return Err(format!("duplicate tool {name}"));
        }
    }
    Ok(names)
}

fn tool_difference(expected: &str, current: &str) -> String {
    let expected = match serde_json::from_str::<Vec<Value>>(expected) {
        Ok(tools) => tools,
        Err(error) => return format!("invalid tool snapshot: {error}"),
    };
    let current: Vec<Value> = serde_json::from_str(current).expect("serialized tool declarations");
    let old = match tools_by_name(&expected) {
        Ok(tools) => tools,
        Err(error) => return error,
    };
    let new = tools_by_name(&current).expect("unique live tool names");
    for (name, tool) in &new {
        match old.get(name) {
            None => return format!("added tool {name}"),
            Some(previous) => {
                if let Some(field) = changed_field(previous, tool, (*name).to_string()) {
                    return field;
                }
            }
        }
    }
    if let Some(name) = old.keys().find(|name| !new.contains_key(*name)) {
        return format!("removed tool {name}");
    }
    if expected != current {
        return "tool order differs; expected snapshots must be sorted by name".into();
    }
    "JSON indentation or formatting differs".into()
}

fn changed_field(expected: &Value, current: &Value, path: String) -> Option<String> {
    if expected == current {
        return None;
    }
    if let (Some(old), Some(new)) = (expected.as_object(), current.as_object()) {
        let keys: BTreeSet<_> = old.keys().chain(new.keys()).collect();
        return keys.into_iter().find_map(|key| {
            let path = format!("{path}/{key}");
            match (old.get(key), new.get(key)) {
                (Some(left), Some(right)) => changed_field(left, right, path),
                (None, Some(_)) => Some(format!("{path}: added")),
                (Some(_), None) => Some(format!("{path}: removed")),
                (None, None) => unreachable!(),
            }
        });
    }
    if let (Some(old), Some(new)) = (expected.as_array(), current.as_array()) {
        for (index, (left, right)) in old.iter().zip(new).enumerate() {
            if let Some(diff) = changed_field(left, right, format!("{path}/{index}")) {
                return Some(diff);
            }
        }
        return Some(format!(
            "{path}: expected {} items; current {}",
            old.len(),
            new.len()
        ));
    }
    Some(format!("{path}: expected {expected}; current {current}"))
}

fn changed_line<'a>(expected: &'a str, current: &'a str) -> (usize, &'a str, &'a str) {
    let mut expected = expected.split_inclusive('\n');
    let mut current = current.split_inclusive('\n');
    for line in 1.. {
        let left = expected.next().unwrap_or_default();
        let right = current.next().unwrap_or_default();
        if left != right {
            return (line, left, right);
        }
        if left.is_empty() {
            break;
        }
    }
    unreachable!("changed_line requires different text")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strict_tool_schema_validation_covers_roots_branches_and_nested_enums() {
        let tools = vec![json!({
            "name": "example",
            "parameters": {
                "properties": {"choice": {"enum": ["a", "b"]}},
                "allOf": [{"if": {"properties": {"choice": {"const": "a"}}}}]
            }
        })];
        let error = validate_tool_schemas(&tools).expect_err("missing types must be refused");
        assert!(error.contains("parameters: properties requires type=object"));
        assert!(error.contains("properties/choice: enum requires an explicit type"));
        assert!(error.contains("allOf/0/if: properties requires type=object"));
        assert!(error.contains("parameters: root requires type=object"));

        let composition_only = vec![json!({
            "name": "example",
            "parameters": {"anyOf": [{"required": ["task"]}]}
        })];
        let error = validate_tool_schemas(&composition_only)
            .expect_err("a composition-only root still requires an object type");
        assert!(error.contains("parameters: root requires type=object"));

        let valid = vec![json!({
            "name": "example",
            "parameters": {
                "type": "object",
                "properties": {"choice": {"type": "string", "enum": ["a", "b"]}},
                "allOf": [{"if": {
                    "type": "object",
                    "properties": {"choice": {"const": "a"}}
                }}]
            }
        })];
        validate_tool_schemas(&valid).expect("explicit schema types are accepted");
    }
}
