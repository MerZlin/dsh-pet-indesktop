//! The configuration service, end to end against a real store.
//!
//! Every test here drives the real SQLite store and the real tool registry; nothing
//! is mocked. The scenarios are the G-CFG ones that can be decided without a model:
//! two saves racing, a lost receipt, an invalid document, a model change during a
//! turn, a revoked execution tier, two pets on different models, and a restart.

use std::path::{Path, PathBuf};

use pet_harness::config_service::{
    apply_stated_wall_clock, configured_wall_clock_ms, stated_wall_clock_ms, Activation,
    ConfigError, ConfigService, LegacySettings, LegacyValue, LiveState, ModelRef, PatchReply,
    PatchRequest, RuntimeFacts, RuntimeInputs,
};
use pet_permission::{ExecTier, PolicyConfig};
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-config-service-{label}-{}-{}",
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

fn connections(extra: Value) -> Value {
    let mut document = json!({
        "connections": [{
            "connectionId": "conn:one",
            "label": "OpenAI 兼容",
            "protocol": "openai_chat",
            "baseUrl": "https://api.example.invalid/v1",
            "credentialRef": "provider/one",
            "models": [{
                "id": "exact-model-a",
                "facts": {
                    "contextWindow": {"value": 131072, "source": "user"},
                    "maxOutputTokens": {"value": 8192, "source": "user"},
                    "toolCalling": {"state": "unknown", "source": "absent"},
                    "imageInput": {"state": "unknown", "source": "absent"},
                    "streaming": {"state": "unknown", "source": "absent"},
                    "thinking": {"state": "unknown", "source": "absent"}
                }
            }]
        }],
        "assistantModelRef": {"connectionId": "conn:one", "modelId": "exact-model-a"},
        "sessionModelRefs": {}
    });
    if let Some(extra) = extra.as_object() {
        for (key, value) in extra {
            document[key] = value.clone();
        }
    }
    document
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

fn service(root: &Path) -> (Store, ConfigService) {
    let store = open(root);
    let service = ConfigService::new(store.clone());
    (store, service)
}

fn seed(service: &ConfigService) {
    let connections = service
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: None,
                patch: connections(json!({})),
                mutation_id: "mutation:seed-connections".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("seed connections");
    let PatchReply::Committed(committed) = connections else {
        panic!("seed must commit");
    };
    assert_eq!(committed.activation, Activation::Applied);

    let execution = service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: None,
                patch: execution(json!({})),
                mutation_id: "mutation:seed-execution".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("seed execution");
    let PatchReply::Committed(committed) = execution else {
        panic!("seed must commit");
    };
    assert_eq!(committed.activation, Activation::Applied);
}

#[test]
fn the_panel_schema_offers_only_the_protocols_this_build_can_encode() {
    let root = temp_root("schema");
    let (_store, service) = service(&root);
    let schema = service.schema();
    assert_eq!(schema["schemaVersion"], "pet-config-v1");
    let protocols: Vec<String> = schema["protocols"]
        .as_array()
        .expect("protocols")
        .iter()
        .map(|value| value.as_str().expect("string").to_string())
        .collect();
    // The panel's list is the *adapter* list, not a vendor list: it is the same constant
    // the validator uses, so a protocol the panel offers can always be saved, and one it
    // does not offer is refused (D2, W12-D2A added the second entry together with its
    // adapter and its recorded-wire tests). An exact-literal assertion here went stale as
    // soon as a second protocol existed; these three say the same rule and stay true.
    assert_eq!(
        protocols,
        pet_harness::config_service::SUPPORTED_PROTOCOLS
            .iter()
            .map(|value| value.to_string())
            .collect::<Vec<String>>(),
        "the schema lists exactly the protocols this build declares it can encode"
    );
    assert_eq!(
        protocols.first().map(String::as_str),
        Some("openai_chat"),
        "the first entry is what a launch that says nothing about protocols reports, so it \
         stays the first protocol"
    );
    for protocol in &protocols {
        service
            .validate(
                ConfigService::CONNECTIONS,
                &connections(json!({
                    "connections": [{
                        "connectionId": "conn:one",
                        "protocol": protocol,
                        "baseUrl": "https://api.example.invalid/v1",
                        "models": [{"id": "exact-model-a"}],
                    }],
                })),
            )
            .iter()
            .for_each(|error| {
                assert_ne!(
                    error.code, "unsupported",
                    "the panel offers {protocol} but the validator refuses it: a button that \
                     cannot work"
                )
            });
    }
    let namespaces: Vec<String> = schema["namespaces"]
        .as_array()
        .expect("namespaces")
        .iter()
        .map(|value| value["id"].as_str().expect("id").to_string())
        .collect();
    assert_eq!(
        namespaces,
        vec![
            ConfigService::CONNECTIONS.to_string(),
            ConfigService::EXECUTION.to_string()
        ]
    );
    // Both pages the panel shows exist, and every field states where it belongs.
    for namespace in schema["namespaces"].as_array().expect("namespaces") {
        assert!(
            !namespace["fields"].as_array().expect("fields").is_empty(),
            "{} must describe its fields",
            namespace["id"]
        );
    }
}

#[test]
fn a_first_save_commits_and_reads_back_after_a_restart() {
    let root = temp_root("roundtrip");
    {
        let (_store, service) = service(&root);
        seed(&service);
        let read = service
            .get(ConfigService::EXECUTION)
            .expect("get")
            .expect("present");
        assert_eq!(read.revision, 1);
        assert_eq!(read.document["execTier"], "workspace");
    }
    let store = open(&root);
    let service = ConfigService::new(store);
    let read = service
        .get(ConfigService::EXECUTION)
        .expect("get")
        .expect("present");
    assert_eq!(read.revision, 1, "a restart must not forget the revision");
    assert_eq!(read.document["execTier"], "workspace");
}

#[test]
fn an_invalid_document_is_refused_before_anything_is_written() {
    let root = temp_root("invalid");
    let (_store, service) = service(&root);
    seed(&service);

    let errors = service.validate(
        ConfigService::CONNECTIONS,
        &connections(json!({"connections": [{"connectionId": "conn:bad"}]})),
    );
    assert!(
        !errors.is_empty(),
        "a connection without a protocol is invalid"
    );
    assert!(errors.iter().any(|error| error.path.contains("protocol")));

    let outcome = service
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: Some(1),
                patch: connections(json!({"connections": [{"connectionId": "conn:bad"}]})),
                mutation_id: "mutation:invalid".to_string(),
            },
            &LiveState::idle(),
        )
        .expect_err("an invalid document must not be written");
    match outcome {
        ConfigError::Invalid(errors) => {
            assert!(errors.iter().any(|error| error.path.contains("protocol")));
        }
        other => panic!("expected Invalid, got {other:?}"),
    }
    assert_eq!(
        service
            .get(ConfigService::CONNECTIONS)
            .expect("get")
            .expect("present")
            .revision,
        1,
        "the refused save must leave the document where it was"
    );
}

/// `authMode` is a declared fact with two spellings — and it is refused wherever nothing could
/// honour it.
///
/// Three claims, and the third is the one a panel cannot make on its own:
/// * absent means `bearer`, so a document saved before the field existed validates unchanged;
/// * `none` validates on the one protocol whose adapter has the switch;
/// * a spelling nobody knows is refused instead of being rounded (a typo read as `bearer` sends
///   the credential the user just said not to send), and `none` on a wire with no such switch is
///   refused by name instead of being saved as a switch the launch quietly drops.
#[test]
fn an_auth_mode_is_one_of_two_spellings_and_only_where_it_can_be_honoured() {
    let root = temp_root("auth-mode");
    let (_store, service) = service(&root);

    let plain = service.validate(ConfigService::CONNECTIONS, &connections(json!({})));
    assert!(
        !plain.iter().any(|error| error.path.contains("authMode")),
        "a document that never states the field is valid, exactly as before: {plain:?}"
    );

    let stated = |protocol: &str, auth_mode: &str| {
        connections(json!({
            "connections": [{
                "connectionId": "conn:one",
                "protocol": protocol,
                "baseUrl": "http://127.0.0.1:11434/v1",
                "authMode": auth_mode,
                "models": [{"id": "exact-model-a"}],
            }],
        }))
    };
    let named = |errors: &[pet_harness::config_service::ValidationError]| {
        errors
            .iter()
            .find(|error| error.path.ends_with("authMode"))
            .cloned()
    };

    let local = service.validate(ConfigService::CONNECTIONS, &stated("openai_chat", "none"));
    assert!(
        !local.iter().any(|error| error.path.contains("authMode")),
        "chat completions can be told to send nothing: {local:?}"
    );

    // Responses is the second OpenAI-shaped wire, and a local engine serving it needs the same
    // switch; the save-time validator asks `AuthMode::honoured_by`, not a hand-kept list.
    let responses = service.validate(
        ConfigService::CONNECTIONS,
        &stated("openai_responses", "none"),
    );
    assert!(
        !responses
            .iter()
            .any(|error| error.path.contains("authMode")),
        "the Responses wire can be told to send nothing too: {responses:?}"
    );

    let typo = service.validate(ConfigService::CONNECTIONS, &stated("openai_chat", "nnoe"));
    let refusal = named(&typo).expect("a mode nobody knows is refused");
    assert_eq!(refusal.code, "enum", "{refusal:?}");
    assert!(
        refusal.message.contains("bearer, none"),
        "the refusal names both spellings so a typo is one edit away from working: {}",
        refusal.message
    );

    let wrong_wire = service.validate(
        ConfigService::CONNECTIONS,
        &stated("anthropic_messages", "none"),
    );
    let refusal = named(&wrong_wire).expect("`none` on a wire with no switch is refused");
    assert_eq!(refusal.code, "unsupported", "{refusal:?}");
    assert!(
        refusal.message.contains("openai_chat"),
        "the refusal names the adapter that does have the switch: {}",
        refusal.message
    );
}

/// A save that changes **how a connection authenticates** cannot take effect in the process
/// that is already running, and the answer has to say so.
///
/// The provider resolves its credential mode once, at launch (`provider_and_target`), and is
/// never rebuilt — so a save that flips `connections[].authMode` leaves the running process
/// sending (or withholding) the header it decided at startup. `applied` here would be a lie
/// about a credential travelling.
///
/// The judgement is by connection id and effective mode, so two things that look like changes
/// are not:
/// * an absent field and an explicit `"bearer"` are one statement;
/// * a mode changed on a connection this process never dials describes nothing it is doing.
#[test]
fn a_connections_auth_mode_change_is_a_restart_and_says_so() {
    let root = temp_root("auth-restart");
    let (store, service) = service(&root);
    seed(&service);
    // The process dials `conn:one`; the product derived `--auth-mode` from this document.
    let running = ConfigService::new(store).with_runtime(RuntimeFacts {
        connection_id: Some("conn:one".to_string()),
        auth_mode: Some(pet_providers::AuthMode::None),
        ..RuntimeFacts::default()
    });

    let document = |auth_mode: Option<&str>| {
        let mut document = connections(json!({}));
        if let Some(mode) = auth_mode {
            document["connections"][0]["authMode"] = json!(mode);
        }
        json!({"connections": document["connections"].clone()})
    };
    let save = |patch: Value, revision: u64, mutation: &str| match running
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: Some(revision),
                patch,
                mutation_id: mutation.to_string(),
            },
            &LiveState::idle(),
        )
        .expect("patch")
    {
        PatchReply::Committed(committed) => committed,
        PatchReply::Conflict(conflict) => panic!("unexpected conflict: {conflict:?}"),
    };

    // Rewriting the mode is a restart, even while idle: nothing about this process's header
    // moved. It is not a narrowing either — the save takes nothing away.
    let flipped = save(document(Some("none")), 1, "mutation:auth-flip");
    assert_eq!(
        flipped.activation,
        Activation::RestartRequired,
        "a live process keeps the credential mode it was launched with"
    );
    assert!(
        !flipped.revoke_immediate,
        "an auth mode is not a permission: nothing was taken away"
    );

    // Restating the same mode changes nothing: a save that only re-states it is still applied.
    let restated = save(document(Some("none")), 2, "mutation:auth-restate");
    assert_eq!(restated.activation, Activation::Applied);

    // A save about something else on the same document is still applied.
    let mut added = document(Some("none"));
    added["connections"][0]["models"]
        .as_array_mut()
        .expect("models")
        .push(json!({"id": "exact-model-b"}));
    let other_field = save(added, 3, "mutation:auth-other-field");
    assert_eq!(
        other_field.activation,
        Activation::Applied,
        "only the auth mode is a launch fact; the rest of the directory still applies"
    );

    // And `bearer` written out where `bearer` was implied is not a change either: the two
    // spellings are one statement.
    let explicit_default = save(
        document(Some("bearer")),
        4,
        "mutation:auth-explicit-default",
    );
    assert_eq!(
        explicit_default.activation,
        Activation::RestartRequired,
        "`none` → `bearer` is a real change of the header this process sends…"
    );
    let implied_default = save(document(None), 5, "mutation:auth-implied-default");
    assert_eq!(
        implied_default.activation,
        Activation::Applied,
        "…while `bearer` written out and `bearer` left absent are the same statement"
    );

    // The panel's catalogue names the same fact, so it can render "重启后生效" from the list it
    // already reads instead of hardcoding a second one.
    assert!(
        service.schema()["restartOnlyPaths"]
            .as_array()
            .expect("a list of paths")
            .iter()
            .any(|path| path == "connections[].authMode"),
        "a restart-only field missing from the catalogue would be drawn as live"
    );
}

/// `runtime.describe` states the mode the process really sends under, and whether the saved
/// document still agrees with it.
///
/// Without this pair the only thing a panel could repeat is the save's activation word — and
/// "已生效" beside a header that still travels is exactly the lie the restart rule prevents.
#[test]
fn the_snapshot_exposes_a_saved_auth_mode_the_process_is_not_using() {
    let root = temp_root("auth-describe");
    let (store, service) = service(&root);
    seed(&service);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let tools = pet_tools::registry(&workspace);
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 2);
    let describe = |auth_mode: Option<pet_providers::AuthMode>| {
        ConfigService::new(store.clone())
            .with_runtime(RuntimeFacts {
                connection_id: Some("conn:one".to_string()),
                auth_mode,
                ..RuntimeFacts::default()
            })
            .describe(&RuntimeInputs {
                session_id: None,
                policy: &policy,
                tools: &tools,
                registry_revision: "registry:test".to_string(),
                live_model: None,
                limits: json!({}),
                host_services: json!({}),
            })
            .expect("describe")
    };

    // The saved document states nothing ⇒ `bearer`.
    let bearer_launch = describe(Some(pet_providers::AuthMode::Bearer));
    assert_eq!(bearer_launch.auth_mode.as_deref(), Some("bearer"));
    assert!(
        bearer_launch.auth_mode_agrees_with_configuration,
        "an absent field is `bearer`, which is what this process sends"
    );
    let local_launch = describe(Some(pet_providers::AuthMode::None));
    assert_eq!(local_launch.auth_mode.as_deref(), Some("none"));
    assert!(
        !local_launch.auth_mode_agrees_with_configuration,
        "the process sends no header while the document says `bearer`"
    );

    // Now the document says `none` as well: the two agree.
    let mut document = connections(json!({}));
    document["connections"][0]["authMode"] = json!("none");
    service
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: Some(1),
                patch: json!({"connections": document["connections"].clone()}),
                mutation_id: "mutation:auth-saved-none".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("patch");
    assert!(
        describe(Some(pet_providers::AuthMode::None)).auth_mode_agrees_with_configuration,
        "the process and the document both say `none`"
    );
    assert!(
        !describe(Some(pet_providers::AuthMode::Bearer)).auth_mode_agrees_with_configuration,
        "and the other direction is just as visible: the process still sends a header"
    );

    // A launch with no provider at all (a scripted turn) sends no request, so it states no
    // mode and contradicts nothing.
    let scripted = describe(None);
    assert_eq!(scripted.auth_mode, None);
    assert!(scripted.auth_mode_agrees_with_configuration);
}

/// An answer ceiling wider than the whole window is refused **at save time**.
///
/// It used to validate cleanly and then fail on the first turn, where the refusal reads as
/// a malfunction rather than as the number the user typed. `contracts/context.md` §7.3 is
/// the same rule `--max-tokens`/`--context-window` enforces at startup, so the sentence the
/// panel shows and the sentence the CLI prints come from one idea.
#[test]
fn a_model_whose_answer_ceiling_is_wider_than_its_window_is_refused_at_save_time() {
    let root = temp_root("context-window");
    let (_store, service) = service(&root);
    seed(&service);

    let mut document = connections(json!({}));
    document["connections"][0]["models"][0]["facts"]["maxOutputTokens"] =
        json!({"value": 200000, "source": "user"});
    let errors = service.validate(ConfigService::CONNECTIONS, &document);
    assert_eq!(
        errors.len(),
        1,
        "exactly one complaint, on the field that carries the bad number: {errors:?}"
    );
    assert!(
        errors[0].path.ends_with("facts.maxOutputTokens"),
        "the error has to name the field the user can fix: {:?}",
        errors[0]
    );
    assert!(
        errors[0].message.contains("part of the same window"),
        "and explain why: {}",
        errors[0].message
    );

    // The same document with a ceiling that fits is valid: this is a comparison, not a ban.
    let mut fitting = connections(json!({}));
    fitting["connections"][0]["models"][0]["facts"]["maxOutputTokens"] =
        json!({"value": 8192, "source": "user"});
    assert!(
        service
            .validate(ConfigService::CONNECTIONS, &fitting)
            .is_empty(),
        "an answer ceiling smaller than the window is a normal declaration"
    );

    // And equal is refused too: an answer that takes the whole window leaves nothing for the
    // prompt, which is what the message says.
    let mut equal = connections(json!({}));
    equal["connections"][0]["models"][0]["facts"]["maxOutputTokens"] =
        json!({"value": 131072, "source": "user"});
    assert!(
        !service
            .validate(ConfigService::CONNECTIONS, &equal)
            .is_empty(),
        "maxOutputTokens == contextWindow leaves no room for the prompt"
    );

    // A model that declares one of the two is not contradicted by the other: the missing
    // number is derived, and refusing a half declaration here would refuse a legal state.
    let mut half = connections(json!({}));
    half["connections"][0]["models"][0]["facts"]
        .as_object_mut()
        .expect("facts")
        .remove("maxOutputTokens");
    assert!(
        service
            .validate(ConfigService::CONNECTIONS, &half)
            .is_empty(),
        "one number is a declaration, not a contradiction"
    );
}

#[test]
fn a_stale_save_keeps_the_users_draft_and_shows_the_difference() {
    let root = temp_root("stale");
    let (_store, service) = service(&root);
    seed(&service);

    let draft = execution(json!({"execTier": "read-only", "approvalMode": "allow"}));
    let outcome = service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(0),
                patch: draft.clone(),
                mutation_id: "mutation:stale".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("patch");
    let PatchReply::Conflict(conflict) = outcome else {
        panic!("expected a conflict, got {outcome:?}");
    };
    assert_eq!(conflict.current_revision, 1);
    assert_eq!(conflict.current_document, execution(json!({})));
    assert_eq!(conflict.draft, draft, "the user's draft is handed back");
    assert!(
        conflict
            .differences
            .iter()
            .any(|row| row.path == "execTier" && row.draft == json!("read-only")),
        "the panel must be able to show what changed: {:?}",
        conflict.differences
    );
}

#[test]
fn a_lost_receipt_retried_with_the_same_mutation_commits_exactly_once() {
    let root = temp_root("lost-receipt");
    let (store, service) = service(&root);
    seed(&service);

    let request = PatchRequest {
        namespace: ConfigService::EXECUTION.to_string(),
        expected_revision: Some(1),
        patch: json!({"execTier": "host-auto"}),
        mutation_id: "mutation:once".to_string(),
    };
    let first = service
        .patch(request.clone(), &LiveState::idle())
        .expect("patch");
    let PatchReply::Committed(first) = first else {
        panic!("expected committed");
    };
    // The client never saw the reply and retries the identical request.
    let retry = service.patch(request, &LiveState::idle()).expect("patch");
    let PatchReply::Committed(retry) = retry else {
        panic!("expected committed");
    };
    assert!(
        retry.replayed,
        "the retry must be answered, not applied again"
    );
    assert_eq!(retry.revision, first.revision);
    assert_eq!(
        service
            .get(ConfigService::EXECUTION)
            .expect("get")
            .expect("present")
            .revision,
        2
    );
    let _ = store;
}

#[test]
fn changing_the_model_during_a_turn_waits_for_the_next_one() {
    let root = temp_root("busy-model");
    let (_store, service) = service(&root);
    seed(&service);

    let outcome = service
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: Some(1),
                patch: json!({"assistantModelRef": {"connectionId": "conn:one", "modelId": "exact-model-a"}}),
                mutation_id: "mutation:busy-model".to_string(),
            },
            &LiveState::turn_running("session:busy"),
        )
        .expect("patch");
    let PatchReply::Committed(committed) = outcome else {
        panic!("expected committed");
    };
    assert_eq!(
        committed.activation,
        Activation::NextTurn,
        "a running turn keeps its snapshot; the new model starts next turn"
    );
}

#[test]
fn revoking_the_execution_tier_takes_effect_immediately_even_during_a_turn() {
    let root = temp_root("revoke");
    let (_store, service) = service(&root);
    seed(&service);

    let outcome = service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(1),
                patch: json!({"execTier": "read-only"}),
                mutation_id: "mutation:revoke".to_string(),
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
        "taking a permission away cannot wait for the next turn"
    );
    assert!(committed.revoke_immediate);
    assert!(
        committed.policy_revision > 1,
        "a revocation must move the policy revision so an old approval cannot cover it"
    );

    // Widening is not a revocation and does wait.
    let widen = service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(2),
                patch: json!({"execTier": "host-auto"}),
                mutation_id: "mutation:widen".to_string(),
            },
            &LiveState::turn_running("session:busy"),
        )
        .expect("patch");
    let PatchReply::Committed(widen) = widen else {
        panic!("expected committed");
    };
    assert_eq!(widen.activation, Activation::NextTurn);
    assert!(
        !widen.revoke_immediate,
        "a new permission is not retroactive"
    );
}

#[test]
fn two_pets_keep_their_own_model() {
    let root = temp_root("two-pets");
    let (_store, service) = service(&root);
    seed(&service);
    let two_models = json!({
        "connections": [{
            "connectionId": "conn:one",
            "label": "A",
            "protocol": "openai_chat",
            "baseUrl": "https://api.example.invalid/v1",
            "credentialRef": "provider/one",
            "models": [
                {"id": "model-for-slot0", "facts": {}},
                {"id": "model-for-slot1", "facts": {}}
            ]
        }, {
            "connectionId": "conn:two",
            "label": "B",
            "protocol": "openai_chat",
            "baseUrl": "https://other.example.invalid/v1",
            "credentialRef": "provider/two",
            "models": [{"id": "model-other-connection", "facts": {}}]
        }],
        "assistantModelRef": {"connectionId": "conn:one", "modelId": "model-for-slot0"},
        "sessionModelRefs": {
            "session:slot1": {"connectionId": "conn:two", "modelId": "model-other-connection"}
        }
    });
    service
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: Some(1),
                patch: two_models,
                mutation_id: "mutation:two-pets".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("patch");

    let slot0 = service
        .resolve_model(Some("session:slot0"))
        .expect("resolve")
        .expect("slot0 has a model");
    let slot1 = service
        .resolve_model(Some("session:slot1"))
        .expect("resolve")
        .expect("slot1 has a model");
    assert_eq!(slot0.model_id, "model-for-slot0");
    assert_eq!(slot1.model_id, "model-other-connection");
    assert_ne!(
        slot0.connection_id, slot1.connection_id,
        "one pet's model must not drag the other's connection along"
    );
}

#[test]
fn the_snapshot_withholds_the_tools_the_operators_switches_refuse() {
    let root = temp_root("snapshot");
    let (_store, service) = service(&root);
    seed(&service);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let tools = pet_tools::registry(&workspace);
    let mut policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 7);
    // The host product's "may run commands" switch is off.
    policy.disabled_capabilities = pet_permission::DisabledCapabilities {
        tools: false,
        write: false,
        exec: true,
    };
    let snapshot = service
        .describe(&RuntimeInputs {
            session_id: Some("session:slot0".to_string()),
            policy: &policy,
            tools: &tools,
            registry_revision: "registry:test".to_string(),
            live_model: None,
            limits: json!({"maxToolCalls": 40}),
            host_services: json!({"webSearch": "none"}),
        })
        .expect("describe");

    assert_eq!(snapshot.policy_revision, 7);
    assert!(
        !snapshot.offered_tools.is_empty(),
        "the turn must still be able to read"
    );
    assert!(
        snapshot
            .withheld_tools
            .iter()
            .any(|tool| tool.name == "exec.run" && tool.reason.contains("HG-U-EXEC")),
        "a withheld tool must name the switch that withholds it: {:?}",
        snapshot.withheld_tools
    );
    for withheld in &snapshot.withheld_tools {
        assert!(
            !snapshot.offered_tools.contains(&withheld.name),
            "{} cannot be both offered and withheld",
            withheld.name
        );
    }
    assert!(!snapshot.digest.is_empty());
    // The digest is a property of the facts, not of the call.
    let again = service
        .describe(&RuntimeInputs {
            session_id: Some("session:slot0".to_string()),
            policy: &policy,
            tools: &tools,
            registry_revision: "registry:test".to_string(),
            live_model: None,
            limits: json!({"maxToolCalls": 40}),
            host_services: json!({"webSearch": "none"}),
        })
        .expect("describe");
    assert_eq!(again.digest, snapshot.digest);
}

#[test]
fn the_snapshot_digest_changes_when_a_fact_changes() {
    let root = temp_root("digest");
    let (_store, service) = service(&root);
    seed(&service);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let tools = pet_tools::registry(&workspace);
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 3);
    let first = service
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

    let mut narrower = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 4);
    narrower.exec_tier = Some(ExecTier::ReadOnly);
    let second = service
        .describe(&RuntimeInputs {
            session_id: None,
            policy: &narrower,
            tools: &tools,
            registry_revision: "registry:test".to_string(),
            live_model: None,
            limits: json!({}),
            host_services: json!({}),
        })
        .expect("describe");
    assert_ne!(
        first.digest, second.digest,
        "a different policy revision must produce a different digest"
    );
    assert_eq!(second.interpreter_grant, "read-only");
}

#[test]
fn importing_legacy_settings_keeps_provenance_and_is_idempotent() {
    let root = temp_root("legacy");
    let (store, service) = service(&root);
    let legacy = LegacySettings {
        migration_version: "pet-config-migration-v1".to_string(),
        values: vec![
            LegacyValue {
                key: "assistant_harness_exec_tier".to_string(),
                value: json!("read-only"),
                source: "config.json".to_string(),
            },
            LegacyValue {
                key: "chat_agent_tool_rounds".to_string(),
                value: json!(12),
                source: "config.json".to_string(),
            },
            LegacyValue {
                key: "assistant_harness_root".to_string(),
                value: json!("D:/projects/demo"),
                source: "config.json".to_string(),
            },
            LegacyValue {
                key: "assistant_harness_verify".to_string(),
                value: json!("off"),
                source: "config.json".to_string(),
            },
            LegacyValue {
                key: "assistant_harness_mystery".to_string(),
                value: json!(true),
                source: "config.json".to_string(),
            },
        ],
    };
    let report = service.import_legacy(&legacy).expect("import");
    assert_eq!(report.imported.len(), 4);
    assert_eq!(
        report.diagnosed.len(),
        1,
        "an unknown key is reported, not dropped"
    );
    assert_eq!(report.diagnosed[0].key, "assistant_harness_mystery");

    let document = service
        .get(ConfigService::EXECUTION)
        .expect("get")
        .expect("present");
    assert_eq!(document.document["execTier"], "read-only");
    assert_eq!(document.document["budgets"]["maxRequests"], 12);
    assert_eq!(
        document.document["workspace"]["canonicalPath"],
        "D:/projects/demo"
    );
    assert_eq!(
        document.document["approvalMode"], "ask",
        "a key nobody stated must not become a permission"
    );
    let provenance = document.document["provenance"]
        .as_array()
        .expect("provenance");
    assert!(provenance.iter().any(|row| {
        row["key"] == "assistant_harness_exec_tier"
            && row["source"] == "config.json"
            && row["migrationVersion"] == "pet-config-migration-v1"
    }));

    // Importing again adds nothing.
    let again = service.import_legacy(&legacy).expect("import");
    assert!(again.already_imported);
    assert_eq!(
        service
            .get(ConfigService::EXECUTION)
            .expect("get")
            .expect("present")
            .revision,
        document.revision
    );
    let _ = store;
}

/// One directory, one identity — whatever spelling reached us.
///
/// The import used to hash the JSON payload of the path while the product hashed the
/// path itself, so the two disagreed about every directory. This is the regression: the
/// spellings below are the ones users actually type (a Windows copy-paste is backslashes,
/// a path with `..` comes out of a picker, a trailing separator comes out of a shell),
/// and the id they produce has to be the one the product already handed `--workspace-id`
/// and the one `runtime.describe` reports back.
#[test]
fn one_directory_has_one_identity_however_it_is_spelled() {
    use pet_harness::config_service::{derived_workspace_id, workspace_display_path};

    let root = temp_root("identity-spellings");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(workspace.join("sub")).expect("workspace");

    let forward = workspace_display_path(&workspace.to_string_lossy());
    let spellings = [
        forward.clone(),
        // A Windows copy-paste.
        forward.replace('/', "\\"),
        // What a directory picker or a shell hands over.
        format!("{forward}/sub/.."),
        format!("{forward}/"),
        // `\\?\C:\…`, the form `std::fs::canonicalize` returns before `display_path`
        // strips it.
        format!("\\\\?\\{}", forward.replace('/', "\\")),
    ];

    let ids: Vec<String> = spellings
        .iter()
        .map(|spelling| derived_workspace_id(spelling))
        .collect();
    for (spelling, id) in spellings.iter().zip(&ids) {
        assert_eq!(
            id, &ids[0],
            "{spelling} derived {id} but {forward} derived {}: one of them is a second \
             workspace holding a copy of the same directory's memories",
            ids[0]
        );
    }
    assert_eq!(ids[0].len(), "ws:".len() + 16, "{}", ids[0]);
    assert!(ids[0]["ws:".len()..].chars().all(|c| c.is_ascii_hexdigit()));

    // A different directory is a different workspace: the id is a function of the path,
    // not a constant and not a default.
    let other = root.join("other");
    std::fs::create_dir_all(&other).expect("other");
    assert_ne!(
        derived_workspace_id(&other.to_string_lossy()),
        ids[0],
        "two directories must not share one workspace"
    );

    // And the document the import writes carries that same id, which `describe` reports
    // back verbatim: `--workspace-id`, the document and the panel are one fact.
    let (store, service) = service(&root);
    seed(&service);
    let legacy = LegacySettings {
        migration_version: "pet-config-migration-v1".to_string(),
        values: vec![
            LegacyValue {
                key: "assistant_harness_exec_tier".to_string(),
                value: json!("read-only"),
                source: "config.json".to_string(),
            },
            LegacyValue {
                key: "assistant_harness_root".to_string(),
                value: json!(forward.clone()),
                source: "config.json".to_string(),
            },
        ],
    };
    service.import_legacy(&legacy).expect("import");
    let document = service
        .get(ConfigService::EXECUTION)
        .expect("get")
        .expect("present");
    assert_eq!(document.document["workspace"]["workspaceId"], json!(ids[0]));
    assert_eq!(
        document.document["workspace"]["canonicalPath"],
        json!(forward),
        "the recorded path is the string the id was hashed from"
    );

    let tools = pet_tools::registry(&workspace);
    let policy = PolicyConfig::for_workspace(&forward, 2);
    let snapshot = service
        .with_runtime(RuntimeFacts {
            workspace_id: Some(derived_workspace_id(&forward)),
            ..RuntimeFacts::default()
        })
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
    assert_eq!(
        snapshot.workspace_id, ids[0],
        "runtime.describe.workspaceId must be the one derived from the path, not a \
         second value the import invented"
    );
    let _ = store;
}

#[test]
fn the_snapshot_records_which_model_the_process_is_really_using() {
    let root = temp_root("live-model");
    let (_store, service) = service(&root);
    seed(&service);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let tools = pet_tools::registry(&workspace);
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 2);
    let inputs = |live: Option<ModelRef>| RuntimeInputs {
        session_id: Some("session:slot0".to_string()),
        policy: &policy,
        tools: &tools,
        registry_revision: "registry:test".to_string(),
        live_model: live,
        limits: json!({}),
        host_services: json!({}),
    };

    let matched = service
        .describe(&inputs(Some(ModelRef {
            connection_id: "conn:one".to_string(),
            model_id: "exact-model-a".to_string(),
            protocol: "openai_chat".to_string(),
        })))
        .expect("describe");
    assert_eq!(matched.model_id.as_deref(), Some("exact-model-a"));
    assert!(
        matched.model_agrees_with_configuration,
        "the configured and the running model are the same here"
    );

    let mismatched = service
        .describe(&inputs(Some(ModelRef {
            connection_id: "conn:one".to_string(),
            model_id: "some-other-model".to_string(),
            protocol: "openai_chat".to_string(),
        })))
        .expect("describe");
    assert!(
        !mismatched.model_agrees_with_configuration,
        "the snapshot must not claim the configured model is the one running"
    );
    assert_ne!(matched.digest, mismatched.digest);
}

/// `budgets.maxWallClockSeconds` is a budget like the other two: what the panel saves is the
/// ceiling the *next* turn runs under, read from the document rather than fixed at launch.
///
/// The two halves of the contract are here. A save lands between two turns, so the next read
/// must see it — that is what makes a saved ceiling bound anything at all. And a turn already
/// running holds its own copy of the configuration: the save cannot retroactively rewrite a
/// deadline that is already being counted down.
#[test]
fn a_saved_wall_clock_bounds_the_next_turn_and_not_the_one_already_running() {
    let root = temp_root("wall-clock");
    let (store, service) = service(&root);
    seed(&service);
    assert_eq!(
        configured_wall_clock_ms(&store),
        Some(1_800_000),
        "the seeded document states 1800 seconds"
    );

    // The turn about to start takes the stored number — as a *statement*, or the loop would
    // treat it as the build default and never enforce it.
    let mut running = pet_loop::LoopConfig::default();
    assert!(apply_stated_wall_clock(
        &mut running,
        configured_wall_clock_ms(&store)
    ));
    assert_eq!(running.wall_clock_limit_ms(), Some(1_800_000));

    let reply = service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(1),
                patch: json!({"budgets": {"maxWallClockSeconds": 90}}),
                mutation_id: "mutation:wall-clock".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("a narrower ceiling is a legal save");
    let PatchReply::Committed(committed) = reply else {
        panic!("the save must commit");
    };
    assert_eq!(committed.revision, 2);
    assert_eq!(
        configured_wall_clock_ms(&store),
        Some(90_000),
        "the next turn reads the newest document"
    );
    assert_eq!(
        running.wall_clock_limit_ms(),
        Some(1_800_000),
        "the turn already running keeps the ceiling it started with"
    );
}

/// A ceiling that cannot survive seconds→milliseconds is refused where it is written, so no
/// document in the store can state a number the turn would have to read as "nothing stated".
#[test]
fn a_wall_clock_too_large_to_be_milliseconds_is_refused_at_the_write_entry() {
    let root = temp_root("wall-clock-overflow");
    let (store, service) = service(&root);
    seed(&service);

    assert_eq!(
        stated_wall_clock_ms(&json!({"budgets": {"maxWallClockSeconds": i64::MAX}})),
        None,
        "the reader never invents a deadline for a number it cannot convert"
    );

    let refused = service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(1),
                patch: json!({"budgets": {"maxWallClockSeconds": i64::MAX}}),
                mutation_id: "mutation:wall-clock-overflow".to_string(),
            },
            &LiveState::idle(),
        )
        .expect_err("a ceiling that wraps must not be saved");
    match refused {
        ConfigError::Invalid(errors) => assert!(
            errors
                .iter()
                .any(|error| error.path == "budgets.maxWallClockSeconds"),
            "the refusal names the field: {errors:?}"
        ),
        other => panic!("expected Invalid, got {other:?}"),
    }
    assert_eq!(
        configured_wall_clock_ms(&store),
        Some(1_800_000),
        "a refused save leaves the document exactly as it was"
    );
}
