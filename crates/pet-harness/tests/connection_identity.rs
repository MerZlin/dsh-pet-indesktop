use std::path::PathBuf;
use std::process::Command;

use pet_harness::config_service::{ConfigService, ModelRef, RuntimeFacts, RuntimeInputs};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::json;

#[test]
fn connection_identity_is_optional_and_separate_from_adapter_identity() {
    let root = std::env::temp_dir().join(format!(
        "pet-connection-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    std::fs::create_dir_all(&root).unwrap();
    let store = Store::open(StoreOptions::new(&root, "profile:test", "instance:test", 1)).unwrap();
    let tools = pet_tools::registry(&root);
    let policy = PolicyConfig::for_workspace(&root.to_string_lossy(), 1);
    for connection_id in [None, Some("conn:default")] {
        let service = ConfigService::new(store.clone()).with_runtime(RuntimeFacts {
            connection_id: connection_id.map(str::to_string),
            provider_id: Some("adapter:separate".to_string()),
            // No launch fact at all: this service describes the document alone, which is
            // the fallback a process that was never told a workspace still uses.
            auth_mode: None,
            workspace_id: None,
            workspace_root: None,
        });
        let snapshot = service
            .describe(&RuntimeInputs {
                session_id: None,
                policy: &policy,
                tools: &tools,
                registry_revision: "registry:test".to_string(),
                live_model: Some(ModelRef {
                    connection_id: connection_id.unwrap_or_default().to_string(),
                    model_id: "model:new".to_string(),
                    protocol: "openai_chat".to_string(),
                }),
                limits: json!({}),
                host_services: json!({}),
            })
            .unwrap();
        assert_eq!(snapshot.provider_id.as_deref(), Some("adapter:separate"));
        assert!(snapshot.model_agrees_with_configuration);
    }
}

#[test]
fn cli_accepts_connection_identity_without_a_provider_rewrite() {
    let executable = PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"));
    let output = Command::new(executable).arg("help").output().unwrap();
    assert!(output.status.success());
    assert!(String::from_utf8(output.stdout)
        .unwrap()
        .contains("--connection-id <id>"));
}
