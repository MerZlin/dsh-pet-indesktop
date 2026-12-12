//! Protocol selection, from the panel's catalogue to the turn's snapshot (D2, W12-D2A).
//!
//! The rule this file pins is the one the second adapter must not break: **a protocol is
//! offered once this build can encode it**, the panel's list is that list, and the snapshot
//! a turn runs under reports the protocol of the connection it was configured with — not a
//! constant. Adding Anthropic must therefore be visible in exactly three places and change
//! nothing about the first protocol.
//!
//! Everything here drives the real SQLite store and the real configuration service.

use std::path::{Path, PathBuf};

use pet_harness::config_service::{
    ConfigError, ConfigService, LiveState, PatchRequest, RuntimeInputs,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-protocol-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn service(root: &Path) -> (Store, ConfigService) {
    let store = Store::open(StoreOptions::new(
        root,
        "profile:test",
        "instance:writer",
        1,
    ))
    .expect("store opens");
    let service = ConfigService::new(store.clone());
    (store, service)
}

/// One connection document, with the protocol as the only variable.
fn connection_document(protocol: &str) -> Value {
    json!({
        "connections": [{
            "connectionId": "conn:one",
            "label": "loopback",
            "protocol": protocol,
            "baseUrl": "https://api.example.invalid/v1",
            "credentialRef": "provider/one",
            "models": [{ "id": "exact-model-a" }]
        }],
        "assistantModelRef": {"connectionId": "conn:one", "modelId": "exact-model-a"},
        "sessionModelRefs": {}
    })
}

fn save_connections(service: &ConfigService, protocol: &str) -> Result<(), ConfigError> {
    let revision = service
        .get(ConfigService::CONNECTIONS)
        .expect("read")
        .map(|reply| reply.revision);
    service
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: revision,
                patch: connection_document(protocol),
                mutation_id: format!("mutation:{protocol}"),
            },
            &LiveState::idle(),
        )
        .map(|_| ())
}

#[test]
fn the_panel_catalogue_lists_both_protocols_this_build_can_encode() {
    let root = temp_root("catalogue");
    let (_store, service) = service(&root);
    let schema = service.schema();
    let protocols: Vec<String> = schema["protocols"]
        .as_array()
        .expect("protocols is a list")
        .iter()
        .filter_map(|value| value.as_str().map(str::to_string))
        .collect();
    assert!(
        protocols.iter().any(|value| value == "openai_chat"),
        "the first protocol is still offered: {protocols:?}"
    );
    assert!(
        protocols.iter().any(|value| value == "anthropic_messages"),
        "a protocol with a real adapter and recorded-wire tests must be offerable, \
         got {protocols:?}"
    );
}

/// W21: the fourth protocol is offered, savable, and expressible in the snapshot, while the
/// default stays the first protocol. A protocol id that no adapter can encode must not enter
/// this list — that is what the refusal test below keeps asserting.
#[test]
fn the_fourth_protocol_is_offered_and_the_default_did_not_move() {
    let root = temp_root("fourth");
    let (_store, service) = service(&root);
    let protocols: Vec<String> = service.schema()["protocols"]
        .as_array()
        .expect("protocols is a list")
        .iter()
        .filter_map(|value| value.as_str().map(str::to_string))
        .collect();
    assert_eq!(
        protocols.first().map(String::as_str),
        Some("openai_chat"),
        "the first entry is the default a launch that says nothing reports: {protocols:?}"
    );
    assert!(
        protocols.iter().any(|value| value == "openai_responses"),
        "the Responses protocol has an adapter and recorded-wire tests, so the panel must \
         offer it; got {protocols:?}"
    );

    save_connections(&service, "openai_responses").expect("an encoded protocol is savable");
    let stored = service
        .get(ConfigService::CONNECTIONS)
        .expect("read")
        .expect("the document is there");
    assert_eq!(
        stored.document["connections"][0]["protocol"],
        "openai_responses"
    );

    let registry = pet_kernel::ports::ToolRegistry::new();
    let policy = PolicyConfig::for_workspace("D:/fake/workspace", 1);
    let snapshot = service
        .describe(&RuntimeInputs {
            session_id: Some("session:one".to_string()),
            policy: &policy,
            tools: &registry,
            registry_revision: "registry:test".to_string(),
            live_model: Some(pet_harness::config_service::ModelRef {
                connection_id: "conn:one".to_string(),
                model_id: "exact-model-a".to_string(),
                protocol: "openai_responses".to_string(),
            }),
            limits: json!({}),
            host_services: json!({}),
        })
        .expect("describe");
    assert_eq!(
        snapshot.protocol.as_deref(),
        Some("openai_responses"),
        "the runtime snapshot has to be able to report the fourth protocol"
    );
}

#[test]
fn a_connection_that_speaks_the_second_protocol_can_be_saved() {
    let root = temp_root("save");
    let (_store, service) = service(&root);
    save_connections(&service, "anthropic_messages").expect("an encoded protocol is savable");
    let stored = service
        .get(ConfigService::CONNECTIONS)
        .expect("read")
        .expect("the document is there");
    assert_eq!(
        stored.document["connections"][0]["protocol"],
        "anthropic_messages"
    );
}

#[test]
fn a_protocol_this_build_cannot_encode_is_still_refused_by_name() {
    let root = temp_root("refuse");
    let (_store, service) = service(&root);
    // The example is a protocol with no adapter at all. `openai_responses` used to be it and
    // became savable once its adapter and recorded-wire tests landed (D2, W21); the negative
    // case itself is unchanged — a name this build cannot encode is refused *and named*.
    let error = save_connections(&service, "cohere_chat")
        .expect_err("a protocol without an adapter is not savable");
    let rendered = format!("{error}");
    assert!(
        rendered.contains("cohere_chat"),
        "the refusal names the protocol it could not accept, got {rendered:?}"
    );
}

#[test]
fn the_snapshot_reports_the_protocol_of_the_connection_it_runs_under() {
    let root = temp_root("snapshot");
    let (_store, service) = service(&root);
    save_connections(&service, "anthropic_messages").expect("save");
    let registry = pet_kernel::ports::ToolRegistry::new();
    let policy = PolicyConfig::for_workspace("D:/fake/workspace", 1);
    let inputs = RuntimeInputs {
        session_id: Some("session:one".to_string()),
        policy: &policy,
        tools: &registry,
        registry_revision: "registry:test".to_string(),
        live_model: Some(pet_harness::config_service::ModelRef {
            connection_id: "conn:one".to_string(),
            model_id: "exact-model-a".to_string(),
            protocol: "anthropic_messages".to_string(),
        }),
        limits: json!({}),
        host_services: json!({}),
    };
    let snapshot = service.describe(&inputs).expect("describe");
    assert_eq!(snapshot.protocol.as_deref(), Some("anthropic_messages"));
}

#[test]
fn the_snapshot_says_nothing_about_a_protocol_when_no_model_is_configured() {
    let root = temp_root("empty");
    let (_store, service) = service(&root);
    let registry = pet_kernel::ports::ToolRegistry::new();
    let policy = PolicyConfig::for_workspace("D:/fake/workspace", 1);
    let inputs = RuntimeInputs {
        session_id: None,
        policy: &policy,
        tools: &registry,
        registry_revision: "registry:test".to_string(),
        live_model: None,
        limits: json!({}),
        host_services: json!({}),
    };
    let snapshot = service.describe(&inputs).expect("describe");
    assert_eq!(snapshot.protocol, None);
}
