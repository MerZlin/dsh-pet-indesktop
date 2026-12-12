//! W15-D4: the declared MCP servers reach the turn's tool table, and the table is the truth.
//!
//! The client crate has its own gate (`pet-tools/tests/h0_w15_d4_mcp.rs`) for the protocol. This
//! file is the harness-level gate, the one that decides whether a user's declaration changes what
//! a *turn* is offered:
//!
//! * `a_declared_server_adds_its_tools_to_offered_tools` — the panel's snapshot
//!   (`runtime.describe`) is where `offeredTools` lives, so that is where an `mcp:` tool has to
//!   appear. A tool the model cannot see is not offered, whatever the registry says.
//! * `the_rest_of_the_tool_table_is_unchanged_by_a_declaration` — with `mcp` absent and with
//!   `mcp.servers: []`, the table is byte-for-byte the table this build had before this lane.
//! * `a_switched_off_server_is_on_no_list_and_is_never_started` — the default is off, and off
//!   means no process, no tool, and a `disabled` row.
//! * `a_broken_server_is_one_error_row_and_the_other_server_still_works`.
//! * `the_state_rows_say_where_it_came_from_and_when_it_was_seen` — every row carries
//!   `observedAt`, and no row carries a credential value.
//! * `restarting_keeps_a_switched_off_server_off` — the declaration is the durable record, so a
//!   second process sees the same thing.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::ports::{
    ModelLimits, Provider, ProviderError, ProviderErrorClass, ProviderOutcome, ProviderRequest,
    ProviderSink,
};
use pet_kernel::{BoxFut, CancelToken};
use pet_rpc::Backend;

// ---------------------------------------------------------------- helpers

const TEST_LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

/// A provider that refuses to answer: this file is about the tool table, and a turn that never
/// reaches the model is a turn whose table was already decided.
struct SilentProvider;

impl Provider for SilentProvider {
    fn provider_id(&self) -> &str {
        "test-w15-silent"
    }

    fn default_model_id(&self) -> &str {
        "test-w15-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(TEST_LIMITS)
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        _sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            Err(ProviderError::new(
                ProviderErrorClass::Transport,
                "this test never reaches a model",
            ))
        })
    }
}

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-harness-w15-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("workspace")).expect("workspace");
    dir
}

fn python() -> String {
    std::env::var("PYTHON").unwrap_or_else(|_| "python".to_string())
}

fn fixture_script() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("pet-tools")
        .join("tests")
        .join("fixtures")
        .join("mcp_stdio_server.py")
}

fn server_entry(state: &Path, server_id: &str, enabled: bool, extra: Value) -> Value {
    let mut command = vec![
        json!(python()),
        json!(fixture_script().display().to_string()),
        json!("--state"),
        json!(state.display().to_string()),
    ];
    if let Some(more) = extra.get("argv").and_then(Value::as_array) {
        for item in more {
            command.push(item.clone());
        }
    }
    let mut entry = json!({
        "serverId": server_id,
        "label": server_id,
        "enabled": enabled,
        "transport": {"kind": "stdio", "command": command},
        "limits": {"timeoutMs": extra.get("timeoutMs").cloned().unwrap_or(json!(20_000)),
                   "maxTools": 16},
    });
    if let Some(filter) = extra.get("toolFilter") {
        entry["toolFilter"] = filter.clone();
    }
    entry
}

fn harness(root: &Path, declaration: Value) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:w15".to_string();
    config.instance_id = "instance:w15".to_string();
    config.instance_epoch = 1;
    config.loop_config.max_output_tokens = Some(400);
    config.host_tools = Some(declaration.to_string());
    Arc::new(
        Harness::open(config)
            .expect("open the harness")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(Arc::new(SilentProvider)),
    )
}

fn offered_tools(harness: &Harness) -> Vec<String> {
    let session = harness.instance_identity().session_id;
    // The same entry point the product's page calls: the snapshot the turn and the panel share.
    let snapshot = harness
        .config_port()
        .expect("the harness owns its configuration")
        .describe(Some(&session))
        .expect("the panel snapshot");
    snapshot["offeredTools"]
        .as_array()
        .expect("offeredTools is a list")
        .iter()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect()
}

// ---------------------------------------------------------------- the cases

#[test]
fn a_declared_server_adds_its_tools_to_offered_tools() {
    let root = temp_dir("offered");
    let harness = harness(
        &root,
        json!({"mcp": {"servers": [server_entry(&root, "fix", true, json!({"toolFilter": {"allow": ["echo"]}}))]}}),
    );
    let offered = offered_tools(&harness);
    assert!(
        offered.iter().any(|name| name == "mcp:fix:echo"),
        "the declared tool has to be in the snapshot the turn and the panel share: {offered:?}"
    );
    // Local tools are still there: a third-party server does not replace this build's tools.
    for local in ["fs.read", "fs.write", "exec.run", "skill.list"] {
        assert!(
            offered.iter().any(|name| name == local),
            "{local} disappeared from {offered:?}"
        );
    }
    let state = harness.mcp_state();
    let rows = state["servers"].as_array().expect("rows");
    assert_eq!(rows.len(), 1, "{state}");
    assert_eq!(rows[0]["serverId"], json!("fix"));
    assert_eq!(rows[0]["status"], json!("ready"), "{state}");
    assert_eq!(rows[0]["transport"], json!("stdio"), "{state}");
    assert!(
        rows[0]["observedAt"].as_u64().unwrap_or(0) > 0,
        "a row without observedAt is a claim about now measured at an unknown time: {state}"
    );
    // The row names the program a person can recognise, never the whole argv: the rest of it
    // may carry a token, and this string reaches a window.
    assert_eq!(rows[0]["target"], json!(python()), "{state}");
    assert!(
        !state.to_string().contains("mcp_stdio_server.py")
            && !state.to_string().contains("--state"),
        "the row leaked the arguments it was declared with: {state}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_rest_of_the_tool_table_is_unchanged_by_a_declaration() {
    let root = temp_dir("unchanged");
    let baseline = offered_tools(&harness(&root, json!({})));
    let empty = offered_tools(&harness(&root, json!({"mcp": {"servers": []}})));
    assert_eq!(
        baseline, empty,
        "an empty MCP declaration must leave the offered table byte-identical"
    );
    assert!(
        !baseline.iter().any(|name| name.starts_with("mcp:")),
        "nothing is declared, so nothing is offered: {baseline:?}"
    );

    // A declaration with one server only *adds*: the difference is exactly the new names.
    let root2 = temp_dir("unchanged-with-one");
    let with_one = offered_tools(&harness(
        &root2,
        json!({"mcp": {"servers": [server_entry(&root2, "fix", true, json!({"toolFilter": {"allow": ["echo"]}}))]}}),
    ));
    let added: Vec<&String> = with_one
        .iter()
        .filter(|name| !baseline.contains(name))
        .collect();
    let removed: Vec<&String> = baseline
        .iter()
        .filter(|name| !with_one.contains(name))
        .collect();
    assert!(removed.is_empty(), "a declaration removed {removed:?}");
    assert!(
        added.iter().all(|name| name.starts_with("mcp:fix:")),
        "a declaration added something that is not from the server: {added:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
    let _ = std::fs::remove_dir_all(&root2);
}

#[test]
fn a_switched_off_server_is_on_no_list_and_is_never_started() {
    let root = temp_dir("off");
    let harness = harness(
        &root,
        json!({"mcp": {"servers": [server_entry(&root, "off", false, json!({"timeoutMs": 5_000}))]}}),
    );
    let offered = offered_tools(&harness);
    assert!(
        !offered.iter().any(|name| name.starts_with("mcp:off:")),
        "{offered:?}"
    );
    let state = harness.mcp_state();
    assert_eq!(state["servers"][0]["status"], json!("disabled"), "{state}");
    assert!(
        !root.join("started").exists(),
        "a switched-off server must not be started at all"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_broken_server_is_one_error_row_and_the_other_server_still_works() {
    let root = temp_dir("broken");
    let mut broken = server_entry(&root, "broken", true, json!({"timeoutMs": 3_000}));
    broken["transport"]["command"] = json!(["definitely-not-a-program-w15"]);
    let harness = harness(
        &root,
        json!({"mcp": {"servers": [
            server_entry(&root, "good", true, json!({"toolFilter": {"allow": ["echo"]}})),
            broken,
        ]}}),
    );
    let offered = offered_tools(&harness);
    assert!(
        offered.iter().any(|name| name == "mcp:good:echo"),
        "one server's failure must not remove another server's tools: {offered:?}"
    );
    assert!(
        !offered.iter().any(|name| name.contains("mcp:broken:")),
        "{offered:?}"
    );
    let state = harness.mcp_state();
    let rows = state["servers"].as_array().expect("rows");
    let broken_row = rows
        .iter()
        .find(|row| row["serverId"] == json!("broken"))
        .expect("the broken server has a row");
    assert_eq!(broken_row["status"], json!("error"), "{state}");
    assert!(
        broken_row["reason"]
            .as_str()
            .unwrap_or_default()
            .contains("definitely-not-a-program-w15"),
        "{state}"
    );
    let good_row = rows
        .iter()
        .find(|row| row["serverId"] == json!("good"))
        .expect("the working server has a row");
    assert_eq!(good_row["status"], json!("ready"), "{state}");
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_state_rows_say_where_it_came_from_and_when_it_was_seen() {
    let root = temp_dir("rows");
    // A credential the declaration names — never a value in the declaration itself.
    std::env::set_var("W15_TEST_TOKEN", "not-a-real-secret");
    let harness = harness(
        &root,
        json!({"mcp": {"servers": [{
            "serverId": "cred",
            "label": "credential server",
            "enabled": false,
            "transport": {"kind": "http", "url": "https://user:pw@example.test/mcp?token=abc",
                          "headers": [{"name": "Authorization", "credentialRef": "W15_TEST_TOKEN"}]},
        }]}}),
    );
    let state = harness.mcp_state();
    let row = &state["servers"][0];
    assert_eq!(row["status"], json!("disabled"), "{state}");
    assert_eq!(
        row["target"],
        json!("https://example.test/mcp"),
        "a row may show the address, never the user-info or the query: {state}"
    );
    assert!(
        !state.to_string().contains("not-a-real-secret"),
        "a credential value must never appear in a state row: {state}"
    );
    assert!(
        state.to_string().contains("W15_TEST_TOKEN"),
        "the declaration's *reference* is what a reader needs to check: {state}"
    );
    std::env::remove_var("W15_TEST_TOKEN");
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn restarting_keeps_a_switched_off_server_off() {
    let root = temp_dir("restart");
    let declaration = json!({"mcp": {"servers": [server_entry(&root, "fix", false, json!({"timeoutMs": 5_000}))]}});
    let first = harness(&root, declaration.clone());
    assert!(!offered_tools(&first)
        .iter()
        .any(|name| name.starts_with("mcp:")));
    drop(first);
    // Same declaration, new process-level state (a fresh harness on the same root).
    let second = harness(&root, declaration);
    assert!(
        !offered_tools(&second)
            .iter()
            .any(|name| name.starts_with("mcp:")),
        "a switched-off server must stay off across a restart"
    );
    assert_eq!(
        second.mcp_state()["servers"][0]["status"],
        json!("disabled")
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_switched_on_server_remembers_nothing_from_the_previous_process() {
    // The other half of the restart story: switching a server *on* is a fresh connection, and
    // the state row says when it was seen rather than pretending it was always there.
    let root = temp_dir("restart-on");
    let declaration = json!({"mcp": {"servers": [server_entry(&root, "fix", true, json!({"toolFilter": {"allow": ["echo"]}}))]}});
    let first = harness(&root, declaration.clone());
    let first_seen = first.mcp_state()["servers"][0]["observedAt"]
        .as_u64()
        .unwrap_or(0);
    assert!(first_seen > 0);
    drop(first);
    let second = harness(&root, declaration);
    let second_seen = second.mcp_state()["servers"][0]["observedAt"]
        .as_u64()
        .unwrap_or(0);
    assert!(
        second_seen >= first_seen,
        "the second process measured its own observation: {first_seen} vs {second_seen}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
