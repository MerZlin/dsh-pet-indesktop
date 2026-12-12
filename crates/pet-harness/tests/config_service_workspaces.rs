//! The workspace registry and the identity a running process reports (M1).
//!
//! The registry exists so that renaming or moving a directory stops changing its identity:
//! memory rows are partitioned by `scope_id`, so an id that follows the path strands every
//! fact the user taught the assistant. These tests decide the three facts that make that
//! true, and that the service tells the truth about them:
//!
//! * a workspace change is `restart_required` — the process runs, and writes, in the one it
//!   was started in — while a narrowing save in the same patch still revokes immediately;
//! * `runtime.describe` answers with the id this process was **launched** with, not the
//!   newest document's;
//! * the registry refuses one directory with two identities and one identity with two
//!   directories, and `workspace` must be a projection of a registered entry.
//!
//! Everything here drives the real store; nothing is mocked.

use std::path::{Path, PathBuf};

use pet_harness::config_service::{
    Activation, ConfigService, LiveState, PatchReply, PatchRequest, RuntimeFacts, RuntimeInputs,
    StorePolicySource,
};
use pet_loop::LivePolicy;
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-config-workspaces-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root,
        "profile:test",
        "instance:writer",
        1,
    ))
    .expect("store opens")
}

fn connections() -> Value {
    json!({
        "connections": [{
            "connectionId": "conn:one",
            "label": "OpenAI 兼容",
            "protocol": "openai_chat",
            "baseUrl": "https://api.example.invalid/v1",
            "credentialRef": "provider/one",
            "models": [{"id": "exact-model-a"}]
        }],
        "assistantModelRef": {"connectionId": "conn:one", "modelId": "exact-model-a"},
        "sessionModelRefs": {}
    })
}

fn execution(extra: Value) -> Value {
    let mut document = json!({
        "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake/workspace"},
        "execTier": "workspace",
        "approvalMode": "ask",
        "budgets": {"maxRequests": 40, "maxInputTokens": 400000, "maxOutputTokens": 32000, "maxWallClockSeconds": 1800},
        "disabledTools": [],
        "hostServices": {"webSearchEngine": "none"}
    });
    if let Some(extra) = extra.as_object() {
        for (key, value) in extra {
            document[key] = value.clone();
        }
    }
    document
}

/// A service with the execution document already saved (revision 1).
fn seeded(root: &Path) -> (Store, ConfigService) {
    let store = open(root);
    let service = ConfigService::new(store.clone());
    for (namespace, document, mutation_id) in [
        (
            ConfigService::CONNECTIONS,
            connections(),
            "mutation:seed-connections",
        ),
        (
            ConfigService::EXECUTION,
            execution(json!({})),
            "mutation:seed-execution",
        ),
    ] {
        let outcome = service
            .patch(
                PatchRequest {
                    namespace: namespace.to_string(),
                    expected_revision: None,
                    patch: document,
                    mutation_id: mutation_id.to_string(),
                },
                &LiveState::idle(),
            )
            .expect("seed");
        assert!(matches!(outcome, PatchReply::Committed(_)));
    }
    (store, service)
}

fn codes(service: &ConfigService, document: &Value) -> Vec<(String, String)> {
    service
        .validate(ConfigService::EXECUTION, document)
        .into_iter()
        .map(|error| (error.path, error.code))
        .collect()
}

/// The same store, described by a process that was **launched** with `workspace_id`.
///
/// A restart label is a statement about a launch fact ("you are running in X, this save says
/// Y"), so every test about it has to state the fact. Without one there is nothing for a
/// save to disagree with. An unbound process still reports no active workspace.
fn launched(store: Store, workspace_id: &str) -> ConfigService {
    ConfigService::new(store).with_runtime(RuntimeFacts {
        connection_id: None,
        provider_id: None,
        auth_mode: None,
        workspace_id: Some(workspace_id.to_string()),
        // No frozen root here on purpose: these cases are about the **identity** half. The
        // root half (same id, new directory) lives in `config_service_workspace_root.rs`.
        workspace_root: None,
    })
}

/// A workspace change cannot be in force in a process that was started in another one.
///
/// `runtime.describe` used to read `workspaceId` straight out of the newest document, so a
/// save that repointed the workspace was described as if this process had moved — while the
/// process kept the `--workspace-id` it started with and every memory row it wrote stayed in
/// the old workspace. Two descriptions, two memory scopes: exactly the defect the service
/// exists to prevent.
#[test]
fn a_workspace_change_needs_a_restart_and_describe_keeps_the_launch_identity() {
    let root = temp_root("workspace-restart");
    let (store, service) = seeded(&root);
    // The process was launched in the workspace the document already names: **that** is what
    // makes the next save an identity change. Without a launch fact there is nothing for a
    // repoint to disagree with (that case has its own test below).
    let running = launched(store.clone(), "ws:one");

    let outcome = running
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(1),
                patch: json!({
                    "workspace": {"workspaceId": "ws:two", "canonicalPath": "D:/fake/other"}
                }),
                mutation_id: "mutation:move-workspace".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("patch");
    let PatchReply::Committed(committed) = outcome else {
        panic!("expected committed");
    };
    assert_eq!(
        committed.activation,
        Activation::RestartRequired,
        "a workspace change is a launch fact: labelling it `applied` claims the running \
         process is in the new workspace when it is not"
    );
    assert!(
        !committed.revoke_immediate,
        "moving the workspace takes nothing away"
    );

    let tool_names = vec!["fs.read".into(), "fs.list".into()];
    let service = service.with_tool_names(tool_names.clone());
    let PatchReply::Committed(_) = service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.into(),
                expected_revision: Some(2),
                patch: json!({"permissionRulesByWorkspace": {
                    "ws:one": [{"source":"project", "effect":"deny", "matcher":"fs.read", "reason":"launch scope"}],
                    "ws:two": [{"source":"project", "effect":"deny", "matcher":"fs.list", "reason":"document scope"}]
                }}),
                mutation_id: "mutation:scoped-rules".into(),
            },
            &LiveState::idle(),
        )
        .expect("save project rules")
    else {
        panic!("revision conflict while saving project rules");
    };
    let tools = pet_tools::registry(&root);
    for (describe, launch_id, denied) in [
        (running, "ws:one", Some("fs.read")),
        (launched(store.clone(), ""), "", None),
        (service, "", None),
    ] {
        let policy = StorePolicySource::new(
            store.clone(),
            PolicyConfig::for_workspace("D:/fake/workspace", 3),
            launch_id,
            tool_names.clone(),
        )
        .policy_now();
        let snapshot = describe
            .describe(&RuntimeInputs {
                session_id: None,
                policy: &policy,
                tools: &tools,
                registry_revision: "registry:test".to_string(),
                live_model: None,
                limits: json!({}),
                host_services: json!({}),
            })
            .expect("describe");
        assert_eq!(snapshot.workspace_id, launch_id);
        for name in ["fs.read", "fs.list"] {
            assert_eq!(
                policy.denied_tools.iter().any(|tool| tool == name),
                denied == Some(name)
            );
            assert_eq!(
                snapshot.withheld_reason(name).is_some(),
                denied == Some(name)
            );
        }
    }
}

/// One save can revoke now and move later, and the answer has to say both.
///
/// The narrowing branch used to run first and answer `applied`, so a patch that moved the
/// workspace *and* tightened a permission claimed the identity change was already in force.
/// The revocation must not be lost by fixing that: it travels as `revoke_immediate`.
#[test]
fn a_save_that_moves_the_workspace_and_revokes_revokes_now_and_moves_later() {
    // ① 有启动事实（这条连接跑在 ws:one）：换工作区 + 收紧 = 两条答案都给。
    let root = temp_root("workspace-mixed-fact");
    let (store, _service) = seeded(&root);
    let running = launched(store, "ws:one");

    let outcome = running
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(1),
                patch: json!({
                    "workspace": {"workspaceId": "ws:two", "canonicalPath": "D:/fake/other"},
                    "execTier": "read-only"
                }),
                mutation_id: "mutation:move-and-revoke".to_string(),
            },
            &LiveState::turn_running("session:busy"),
        )
        .expect("patch");
    let PatchReply::Committed(committed) = outcome else {
        panic!("expected committed");
    };
    assert_eq!(
        committed.activation,
        Activation::RestartRequired,
        "the identity half is still a launch fact"
    );
    assert!(
        committed.revoke_immediate,
        "the revoked permission cannot survive the save just because the same patch also \
         moved the workspace"
    );
    assert!(
        committed.policy_revision > 1,
        "a revocation moves the policy revision so an old approval cannot cover it"
    );

    // ② 同一个补丁，打给一个**没有**启动事实的进程：文档就是它报出来的身份，所以换工作区
    // 即时生效——而收权这一半与"谁被告知了哪个工作区"无关，照样立刻生效。
    let root = temp_root("workspace-mixed-no-fact");
    let (_store, service) = seeded(&root);
    let outcome = service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(1),
                patch: json!({
                    "workspace": {"workspaceId": "ws:two", "canonicalPath": "D:/fake/other"},
                    "execTier": "read-only"
                }),
                mutation_id: "mutation:move-and-revoke-no-fact".to_string(),
            },
            &LiveState::turn_running("session:busy"),
        )
        .expect("patch");
    let PatchReply::Committed(committed) = outcome else {
        panic!("expected committed");
    };
    assert_eq!(
        committed.activation,
        Activation::Applied,
        "with no launch fact the document *is* the identity this process reports"
    );
    assert!(
        committed.revoke_immediate,
        "a revocation does not depend on who was told which workspace"
    );
}

/// The first save of a fresh profile registers the identity the process already runs under.
///
/// This is the label that matters most in practice: a new user picks a workspace, saves, and
/// the panel must say "已生效" — not "重启后生效" for a save that changed nothing about the
/// process. The key going from absent to present is not an identity change; the identity is
/// the same one the process was launched with.
#[test]
fn the_first_save_registers_the_running_identity_and_takes_effect_now() {
    let root = temp_root("workspace-first-save");
    let store = open(&root);
    let running = launched(store, "ws:one");

    let outcome = running
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: None,
                patch: connections(),
                mutation_id: "mutation:first-connections".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("seed connections");
    assert!(matches!(outcome, PatchReply::Committed(_)));

    let outcome = running
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: None,
                patch: execution(json!({})),
                mutation_id: "mutation:first-execution".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("first execution save");
    let PatchReply::Committed(committed) = outcome else {
        panic!("expected committed");
    };
    assert_eq!(
        committed.activation,
        Activation::Applied,
        "writing the identity this process already runs with is bookkeeping, not a restart"
    );
    assert!(!committed.revoke_immediate);
    assert_eq!(
        committed.revision, 1,
        "the first save needs no second write"
    );

    // Moving away is an identity change; coming back is not (the process is already there,
    // the document is just catching up).
    let outcome = running
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(1),
                patch: json!({"workspace": {"workspaceId": "ws:two", "canonicalPath": "D:/fake/other"}}),
                mutation_id: "mutation:first-move-away".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("move away");
    let PatchReply::Committed(moved) = outcome else {
        panic!("expected committed");
    };
    assert_eq!(moved.activation, Activation::RestartRequired);

    let outcome = running
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(2),
                patch: json!({"workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake/workspace"}}),
                mutation_id: "mutation:first-move-back".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("move back");
    let PatchReply::Committed(back) = outcome else {
        panic!("expected committed");
    };
    assert_eq!(
        back.activation,
        Activation::Applied,
        "the document catching up with the launch fact is in force by definition"
    );
}

/// Restating the launch facts is bookkeeping, not an identity change.
///
/// The settings page writes `workspace` every time it saves. When the values it writes are the
/// ones this process was launched with — same id, same directory — nothing about the process
/// changes, so the save takes effect immediately. (A *different* directory with the same id is
/// a restart: the root is a launch fact too. `config_service_workspace_root.rs` owns that case.)
#[test]
fn restating_the_launch_facts_does_not_ask_for_a_restart() {
    let root = temp_root("workspace-restate");
    let (store, _service) = seeded(&root);
    let running = ConfigService::new(store).with_runtime(RuntimeFacts {
        connection_id: None,
        provider_id: None,
        auth_mode: None,
        workspace_id: Some("ws:one".to_string()),
        workspace_root: Some("D:/fake/workspace".to_string()),
    });

    let outcome = running
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(1),
                patch: json!({
                    "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake/workspace"},
                    "workspaces": [{
                        "workspaceId": "ws:one",
                        "canonicalPath": "D:/fake/workspace",
                        "formerPaths": [],
                        "registeredAt": "2026-11-18T00:00:00.000Z"
                    }]
                }),
                mutation_id: "mutation:restate".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("restate");
    let PatchReply::Committed(committed) = outcome else {
        panic!("expected committed");
    };
    assert_eq!(
        committed.activation,
        Activation::Applied,
        "the save states the facts this process already runs with"
    );
    assert!(!committed.revoke_immediate);
}

/// One directory, one identity; one identity, one directory.
///
/// Each rejection below is a way the table could lie about where a memory row belongs: two
/// entries sharing an id cannot say which directory a row is about, and two entries sharing
/// a path are the split the registry exists to prevent.
#[test]
fn the_registry_refuses_a_split_or_a_shared_identity() {
    let root = temp_root("workspace-registry-validate");
    let store = open(&root);
    let service = ConfigService::new(store);

    let registered = json!({
        "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake/workspace"},
        "workspaces": [{
            "workspaceId": "ws:one",
            "canonicalPath": "D:/fake/workspace",
            "formerPaths": ["D:/fake/old"],
            "registeredAt": "2026-11-18T00:00:00.000Z"
        }]
    });
    let registered_document = execution(registered);
    assert!(
        codes(&service, &registered_document).is_empty(),
        "a registered workspace with one former path is a valid document: {:?}",
        codes(&service, &registered_document)
    );

    // Two directories under one id.
    let shared_id = execution(json!({
        "workspaces": [
            {"workspaceId": "ws:one", "canonicalPath": "D:/fake/workspace"},
            {"workspaceId": "ws:one", "canonicalPath": "D:/fake/other"}
        ]
    }));
    assert!(
        codes(&service, &shared_id).contains(&(
            "workspaces[1].workspaceId".to_string(),
            "duplicate".to_string()
        )),
        "{:?}",
        codes(&service, &shared_id)
    );

    // One directory under two ids.
    let shared_path = execution(json!({
        "workspaces": [
            {"workspaceId": "ws:one", "canonicalPath": "D:/fake/workspace"},
            {"workspaceId": "ws:two", "canonicalPath": "D:/fake/workspace"}
        ]
    }));
    assert!(
        codes(&service, &shared_path).contains(&(
            "workspaces[1].canonicalPath".to_string(),
            "duplicate".to_string()
        )),
        "{:?}",
        codes(&service, &shared_path)
    );

    // The projection points at an identity nobody registered.
    let unregistered = execution(json!({
        "workspaces": [{"workspaceId": "ws:other", "canonicalPath": "D:/fake/other"}]
    }));
    assert!(
        codes(&service, &unregistered).contains(&(
            "workspace.workspaceId".to_string(),
            "unknown_workspace".to_string()
        )),
        "a document pointing at an unregistered workspace would mint a second identity on \
         save: {:?}",
        codes(&service, &unregistered)
    );

    // The projection and the entry disagree about where that identity is.
    let moved_without_recording = execution(json!({
        "workspaces": [{"workspaceId": "ws:one", "canonicalPath": "D:/fake/elsewhere"}]
    }));
    assert!(
        codes(&service, &moved_without_recording).contains(&(
            "workspace.canonicalPath".to_string(),
            "registry_mismatch".to_string()
        )),
        "a move has to be recorded on the entry, not only on the projection: {:?}",
        codes(&service, &moved_without_recording)
    );

    // A path that is both current and former says nothing about where the workspace is.
    let current_is_former = execution(json!({
        "workspaces": [{
            "workspaceId": "ws:one",
            "canonicalPath": "D:/fake/workspace",
            "formerPaths": ["D:/fake/workspace"]
        }]
    }));
    assert!(
        codes(&service, &current_is_former).contains(&(
            "workspaces[0].formerPaths[0]".to_string(),
            "duplicate".to_string()
        )),
        "{:?}",
        codes(&service, &current_is_former)
    );

    // The same path cannot be one entry's history and another entry's present.
    let history_overlaps_present = execution(json!({
        "workspaces": [
            {"workspaceId": "ws:one", "canonicalPath": "D:/fake/workspace"},
            {"workspaceId": "ws:two", "canonicalPath": "D:/fake/other", "formerPaths": ["D:/fake/workspace"]}
        ]
    }));
    assert!(
        codes(&service, &history_overlaps_present)
            .contains(&("workspaces".to_string(), "duplicate".to_string())),
        "{:?}",
        codes(&service, &history_overlaps_present)
    );
}

/// Registration is idempotent by `mutationId`: a retry reads the first answer back.
///
/// "Register this workspace" arrives twice for one reason or another (a lost receipt, a
/// second window). The ledger is why the answer is one entry and one revision instead of
/// two identities for one directory — the product's own guard against writing a second copy
/// per attempt.
#[test]
fn registering_the_same_workspace_twice_writes_one_entry() {
    let root = temp_root("workspace-register-twice");
    let (_store, service) = seeded(&root);
    let registration = json!({
        "workspaces": [{
            "workspaceId": "ws:one",
            "canonicalPath": "D:/fake/workspace",
            "formerPaths": [],
            "registeredAt": "2026-11-18T00:00:00.000Z"
        }],
        "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake/workspace"}
    });
    let request = |expected: Option<u64>| PatchRequest {
        namespace: ConfigService::EXECUTION.to_string(),
        expected_revision: expected,
        patch: registration.clone(),
        mutation_id: "mutation:workspace-register:deadbeef".to_string(),
    };

    let first = service
        .patch(request(Some(1)), &LiveState::idle())
        .expect("register");
    let PatchReply::Committed(first) = first else {
        panic!("expected committed");
    };
    assert!(!first.replayed);
    assert_eq!(
        first.activation,
        Activation::Applied,
        "the projection already named this workspace, so nothing restart-only changed"
    );
    assert_eq!(first.revision, 2);

    // The same save again, with the revision the caller *first* read: the ledger answers
    // with what happened, not with a conflict.
    let second = service
        .patch(request(Some(1)), &LiveState::idle())
        .expect("replay");
    let PatchReply::Committed(second) = second else {
        panic!("expected the recorded answer");
    };
    assert!(second.replayed, "a retry must be answered from the ledger");
    assert_eq!(second.revision, 2, "the retry wrote nothing");

    let document = service
        .get(ConfigService::EXECUTION)
        .expect("get")
        .expect("present")
        .document;
    let entries = document["workspaces"].as_array().expect("workspaces");
    assert_eq!(
        entries.len(),
        1,
        "one directory, one entry — a second entry is a second workspace holding the same \
         memories: {document}"
    );
    assert_eq!(entries[0]["workspaceId"], json!("ws:one"));
}
