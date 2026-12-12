//! W13-MODE: the tier is remembered **per workspace**, and the resolution order is one line
//! of truth.
//!
//! `docs/plans/MODE-SELECTOR-AND-ECOSYSTEM-2026-11-16.md` §3.6 decided the shape after
//! comparing five upstreams: the choice is a fact about a place, not about a conversation.
//! In this product a serve process is bound to one workspace (`PolicyConfig::for_workspace`
//! is read once at launch), so "per workspace" needs no new parameter on `LivePolicy` — the
//! document just has to hold a map and the reader has to look in it first.
//!
//! The order asserted below is the whole contract:
//!
//! ```text
//! execTierByWorkspace[workspaceRoot]  →  execTier  →  the launch statement (argv)
//! ```
//!
//! A missing key at any step falls through to the next, and nothing is invented at the end:
//! a process nobody told a tier keeps `None`, which is the pre-tier behaviour exactly.

use std::path::{Path, PathBuf};

use serde_json::json;

use pet_harness::config_service::{
    Activation, ConfigService, LiveState, PatchReply, PatchRequest, StorePolicySource,
};
use pet_loop::LivePolicy;
use pet_permission::{ExecTier, PolicyConfig};
use pet_store::{Store, StoreOptions};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-w13-tierws-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("root");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:w13tierws",
        1,
    ))
    .expect("store opens")
}

fn execution(extra: serde_json::Value) -> serde_json::Value {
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

/// A launch policy that says `read-only` on its command line, so the resolution order can be
/// told apart from "the base already said the answer".
fn launch_policy(workspace: &str) -> PolicyConfig {
    let mut policy = PolicyConfig::for_workspace(workspace, 1);
    policy
        .declare_exec_tier(Some(ExecTier::ReadOnly), false)
        .expect("one statement");
    policy
}

fn save(service: &ConfigService, document: serde_json::Value) -> PatchReply {
    // One mutation id per save: the service refuses a second commit under an id it already
    // used for a different request (that refusal is what makes a lost receipt safe).
    let mutation_id = format!("mutation:w13-tier-{}", pet_kernel::time::now_epoch_millis());
    service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: None,
                patch: document,
                mutation_id,
            },
            &LiveState::idle(),
        )
        .expect("patch")
}

const WORKSPACE: &str = "D:/fake/workspace";

#[test]
fn persisted_rules_merge_by_effect_and_workspace_identity_and_reload_at_each_read() {
    let root = temp_root("rules");
    let store = open(&root);
    let service = ConfigService::new(store.clone()).with_tool_names(vec![
        "fs.write".into(),
        "fs.read".into(),
        "fs.list".into(),
    ]);
    let rules = json!({
        "permissionRules": [
            {"source": "user", "effect": "deny", "matcher": "fs.write", "reason": "operator-wide restriction"},
            {"source": "user", "effect": "allow", "matcher": "fs.read", "reason": "operator read policy"}
        ],
        "permissionRulesByWorkspace": {
            "ws:one": [
                {"source": "project", "effect": "allow", "matcher": "fs.write", "reason": "project request cannot widen user deny"},
                {"source": "project", "effect": "deny", "matcher": "fs.read", "reason": "project-specific deny"}
            ],
            "ws:two": [
                {"source": "project", "effect": "allow", "matcher": "fs.list", "reason": "another workspace"}
            ]
        }
    });
    assert!(service
        .validate(ConfigService::EXECUTION, &execution(rules.clone()))
        .is_empty());
    save(&service, execution(rules));

    let one = StorePolicySource::new(
        store.clone(),
        PolicyConfig::for_workspace(WORKSPACE, 1),
        "ws:one",
        vec!["fs.write".into(), "fs.read".into(), "fs.list".into()],
    );
    let resolved = one.policy_now();
    assert!(resolved.denied_tools.iter().any(|name| name == "fs.write"));
    assert!(resolved.denied_tools.iter().any(|name| name == "fs.read"));
    assert!(resolved.allowed_tools.iter().any(|name| name == "fs.write"));

    let two = StorePolicySource::new(
        store.clone(),
        PolicyConfig::for_workspace(WORKSPACE, 1),
        "ws:two",
        vec!["fs.write".into(), "fs.read".into(), "fs.list".into()],
    );
    let resolved = two.policy_now();
    assert!(resolved.denied_tools.iter().any(|name| name == "fs.write"));
    assert!(!resolved.denied_tools.iter().any(|name| name == "fs.read"));
    assert!(resolved.allowed_tools.iter().any(|name| name == "fs.list"));

    let next = json!({
        "permissionRules": [
            {"source": "user", "effect": "ask", "matcher": "fs.read", "reason": "revised user rule"}
        ],
        "permissionRulesByWorkspace": null
    });
    service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(1),
                patch: execution(next),
                mutation_id: "mutation:w13-rules-reload".into(),
            },
            &LiveState::idle(),
        )
        .expect("save revised rules");
    let reloaded = one.policy_now();
    assert!(reloaded
        .permission_ask_tools
        .iter()
        .any(|name| name == "fs.read"));
    assert!(!reloaded.denied_tools.iter().any(|name| name == "fs.read"));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn malformed_and_unknown_tool_rules_are_rejected_and_never_silently_ignored() {
    let root = temp_root("invalid-rules");
    let store = open(&root);
    let service = ConfigService::new(store.clone());
    for rules in [
        json!([{"source":"user","effect":"maybe","matcher":"fs.read","reason":"bad effect"}]),
        json!([{"source":"user","effect":"allow","matcher":"fs.read","reason":""}]),
    ] {
        let document = execution(json!({"permissionRules": rules}));
        assert!(!service
            .validate(ConfigService::EXECUTION, &document)
            .is_empty());
    }
    let invalid = execution(json!({"permissionRules": [
        {"source":"user","effect":"allow","matcher":"future.tool","reason":"unknown tool"}
    ]}));
    assert!(!service
        .validate(ConfigService::EXECUTION, &invalid)
        .is_empty());
    save(
        &ConfigService::new(store.clone()).with_tool_names(vec!["future.tool".into()]),
        invalid,
    );
    let policy = StorePolicySource::new(
        store,
        PolicyConfig::for_workspace(WORKSPACE, 1),
        "ws:one",
        vec!["fs.read".into()],
    )
    .policy_now();
    assert!(policy.capability_declaration_error.is_some());
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_workspace_map_wins_over_the_document_default_and_the_launch_statement() {
    let root = temp_root("order");
    let store = open(&root);
    let service = ConfigService::new(store.clone());
    let reply = save(
        &service,
        execution(json!({
            "execTier": "workspace",
            "execTierByWorkspace": {"D:/fake/workspace": "host-auto"},
        })),
    );
    let PatchReply::Committed(committed) = reply else {
        panic!("the map has to be part of the document: {reply:?}");
    };
    assert_eq!(
        committed.activation,
        Activation::Applied,
        "a first save is applied, not queued"
    );

    let source = StorePolicySource::new(store.clone(), launch_policy(WORKSPACE), "ws:one", vec![]);
    assert_eq!(
        source.policy_now().exec_tier_now(),
        Some(ExecTier::HostAuto),
        "the map wins over `execTier` and over the launch statement"
    );

    // A different workspace in the same process falls back to the document default —
    // that is what "per workspace" means, and it is why the key is the workspace root.
    let other = StorePolicySource::new(store, launch_policy("D:/fake/other"), "ws:two", vec![]);
    assert_eq!(
        other.policy_now().exec_tier_now(),
        Some(ExecTier::Workspace),
        "an unlisted workspace gets `execTier`"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn with_no_map_entry_the_document_default_applies_and_with_no_document_the_launch_does() {
    let root = temp_root("fallback");
    let store = open(&root);
    let service = ConfigService::new(store.clone());

    // No document at all: the launch statement is the answer, exactly as before.
    let source = StorePolicySource::new(store.clone(), launch_policy(WORKSPACE), "ws:one", vec![]);
    assert_eq!(
        source.policy_now().exec_tier_now(),
        Some(ExecTier::ReadOnly)
    );

    // A document with no map entry, and an `execTier` that differs from the launch: the
    // document is the user's choice, so it wins.
    save(&service, execution(json!({"execTier": "workspace"})));
    let source = StorePolicySource::new(store.clone(), launch_policy(WORKSPACE), "ws:one", vec![]);
    assert_eq!(
        source.policy_now().exec_tier_now(),
        Some(ExecTier::Workspace)
    );

    // An empty map is the same as no map: a broken key must not become an authorization.
    save(
        &service,
        execution(json!({"execTier": "workspace", "execTierByWorkspace": {}})),
    );
    let source = StorePolicySource::new(store, launch_policy(WORKSPACE), "ws:one", vec![]);
    assert_eq!(
        source.policy_now().exec_tier_now(),
        Some(ExecTier::Workspace)
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_tier_this_build_does_not_know_is_refused_rather_than_read_as_the_nearest() {
    let root = temp_root("bad");
    let store = open(&root);
    let service = ConfigService::new(store.clone());
    for document in [
        execution(json!({"execTierByWorkspace": {"D:/fake/workspace": "readonly"}})),
        execution(json!({"execTierByWorkspace": {"D:/fake/workspace": "Host-Auto"}})),
        execution(json!({"execTierByWorkspace": {"D:/fake/workspace": 3}})),
        execution(json!({"execTierByWorkspace": []})),
    ] {
        let errors = service.validate(ConfigService::EXECUTION, &document);
        assert!(
            !errors.is_empty(),
            "an unreadable map entry must be refused, not repaired: {document}"
        );
        assert!(
            errors
                .iter()
                .all(|error| error.path.starts_with("execTierByWorkspace")),
            "the error has to name the field: {errors:?}"
        );
    }
    // The good shape validates cleanly, which is what makes the four refusals above mean
    // something.
    assert!(service
        .validate(
            ConfigService::EXECUTION,
            &execution(json!({"execTierByWorkspace": {"D:/fake/workspace": "host-auto"}}))
        )
        .is_empty());
    let _ = std::fs::remove_dir_all(&root);
}

/// Narrowing is immediate (§3.6): dropping one workspace from `host-auto` to `workspace` is a
/// revocation for that workspace, and the activation says so instead of "next turn".
#[test]
fn lowering_one_workspace_is_a_revocation() {
    let root = temp_root("narrow");
    let store = open(&root);
    let service = ConfigService::new(store.clone());
    save(
        &service,
        execution(json!({
            "execTier": "workspace",
            "execTierByWorkspace": {"D:/fake/workspace": "host-auto"},
        })),
    );
    let reply = service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(1),
                patch: execution(json!({
                    "execTier": "workspace",
                    "execTierByWorkspace": {"D:/fake/workspace": "workspace"},
                })),
                mutation_id: "mutation:w13-narrow".to_string(),
            },
            &LiveState::turn_running("session:s1"),
        )
        .expect("patch");
    let PatchReply::Committed(committed) = reply else {
        panic!("expected a commit, got {reply:?}");
    };
    assert_eq!(
        committed.activation,
        Activation::Applied,
        "taking a reach away may not wait for the next turn"
    );
    let source = StorePolicySource::new(store, launch_policy(WORKSPACE), "ws:one", vec![]);
    assert_eq!(
        source.policy_now().exec_tier_now(),
        Some(ExecTier::Workspace)
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The map's key is a **path**, and Windows writes one path two ways.
///
/// W14-CONFIG-WIRE found this with a real serve: the process canonicalises its workspace
/// root to `D:/fake/workspace` (forward slashes), and the panel that saved
/// `execTierByWorkspace["D:\fake\workspace"] = "host-auto"` got `workspace` back — no
/// error, no warning, the map entry simply never matched and `execTier` decided instead.
/// A user who had just chosen the wide tier for that folder saw the narrow one, and the
/// only way to notice was to read `interpreterGrant`.
///
/// So the lookup normalises the separator as well as the case. It must still be a
/// **path** comparison: a different directory is not a match, and a prefix of one is not
/// a match either (a key that merely starts the same way would hand a tier to the wrong
/// folder).
#[test]
fn a_workspace_key_written_with_native_separators_or_other_case_is_still_found() {
    let root = temp_root("separators");
    let store = open(&root);
    let service = ConfigService::new(store.clone());
    save(
        &service,
        execution(json!({
            "execTier": "workspace",
            "execTierByWorkspace": {"D:\\fake\\workspace": "host-auto"},
        })),
    );

    let native = StorePolicySource::new(store.clone(), launch_policy(WORKSPACE), "ws:one", vec![]);
    assert_eq!(
        native.policy_now().exec_tier_now(),
        Some(ExecTier::HostAuto),
        "the process spells the root with forward slashes; the saved key uses the \
         platform's native ones — one path, two spellings, one answer"
    );

    let folded = StorePolicySource::new(
        store.clone(),
        launch_policy("d:/FAKE/workspace"),
        "ws:one",
        vec![],
    );
    assert_eq!(
        folded.policy_now().exec_tier_now(),
        Some(ExecTier::HostAuto),
        "Windows paths are case-insensitive, so a differently-cased root is the same place"
    );

    // Not a match: a different directory, and a path that only shares a prefix.
    for other in ["D:/fake/workspace2", "D:/fake", "D:/fake/other"] {
        let source =
            StorePolicySource::new(store.clone(), launch_policy(other), "ws:other", vec![]);
        assert_eq!(
            source.policy_now().exec_tier_now(),
            Some(ExecTier::Workspace),
            "{other} is not the folder the user chose, so it keeps the document default"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}
