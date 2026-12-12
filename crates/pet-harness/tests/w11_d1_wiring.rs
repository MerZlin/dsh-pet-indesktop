//! W11-D1WIRE: the turn reads one snapshot, and that snapshot reaches the record.
//!
//! `evidence/45/H0-D1-CONFIG-SERVICE` §3.1 shipped `EffectiveRuntimeSnapshot` with a
//! canonical digest and then stopped, because the three consumers were outside its lane:
//! the declarations attached to a request and the capability section of the system prompt
//! were still re-derived in `pet-loop`, each request's digest reached no record, and
//! nothing on the dispatch side read the policy generation the service kept reporting.
//! That is "facts, no execution point" — the same shape as A03/X14, where a declaration
//! and the dispatch that honours it were two answers.
//!
//! Every case here reads what happened, not what the harness says happened:
//!
//! * `a_narrowing_save_...` — save a revocation, run the next turn, and compare the
//!   request's `tools` array, the prompt's denial line and the audit digest against the
//!   panel's own `runtime.describe` (through the real `ConfigPort`, not a rebuild);
//! * `every_model_request_...` — one audit row per request carrying the digest and the
//!   revisions that make "which configuration was in force" answerable later;
//! * `a_revocation_between_two_calls_...` — the second call of the same turn is refused
//!   and the file it would have written does not exist;
//! * `a_revocation_during_the_approval_...` — a human allowed the call and the operator
//!   took the capability away before the side effect started: nothing starts;
//! * `a_widening_save_...` — a save that grants a tool does not pour it into a turn that
//!   is already running.

use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::{Harness, HarnessConfig};
use pet_kernel::ports::{
    BoxFut, ModelCapabilities, ModelLimits, PermissionMode, Provider, ProviderError,
    ProviderOutcome, ProviderRequest, ProviderSink, Role,
};
use pet_kernel::CancelToken;
use pet_loop::{
    ApprovalBroker, ApprovalDecision, ApprovalReply, ApprovalRequest, NullDisplay, SharedSteering,
    TurnControl,
};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_rpc::Backend;
use pet_store::{AuditEntry, Store, StoreOptions};

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> std::path::PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-w11-d1-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// A complete execution document.
///
/// The service validates the whole document on every save, so a patch that names only the
/// field under test still has to carry the rest. `disabledTools` is the parameter because
/// it is the field the revocation cases change.
fn execution(disabled_tools: Value) -> Value {
    json!({
        "workspace": {"workspaceId": "ws:one", "canonicalPath": "D:/fake/workspace"},
        "execTier": "workspace",
        "approvalMode": "ask",
        "budgets": {"maxRequests": 40, "maxInputTokens": 400000, "maxOutputTokens": 32000, "maxWallClockSeconds": 1800},
        "disabledTools": disabled_tools,
        "hostServices": {"webSearchEngine": "none"}
    })
}

fn connections() -> Value {
    json!({
        "connections": [{
            "connectionId": "conn:one",
            "label": "OpenAI compatible",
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
    })
}

/// Saves a whole document, reading the current revision so the compare-and-swap is honest.
fn save(service: &ConfigService, namespace: &str, document: Value, mutation: &str) {
    let current = service
        .get(namespace)
        .expect("read")
        .map(|row| row.revision);
    match service
        .patch(
            PatchRequest {
                namespace: namespace.to_string(),
                expected_revision: current,
                patch: document,
                mutation_id: mutation.to_string(),
            },
            &LiveState::idle(),
        )
        .expect("patch")
    {
        PatchReply::Committed(committed) => assert!(committed.revision > 0),
        PatchReply::Conflict(conflict) => {
            panic!(
                "unexpected conflict at revision {}",
                conflict.current_revision
            )
        }
    }
}

/// Seeds both documents into a fresh data root, before any harness opens it.
fn seed_documents(root: &std::path::Path, disabled_tools: Value) {
    let store = Store::open(StoreOptions::new(root, "profile:w11", "instance:seed", 1))
        .expect("seed store opens");
    let service = ConfigService::new(store);
    save(
        &service,
        ConfigService::CONNECTIONS,
        connections(),
        "mutation:seed-conn",
    );
    save(
        &service,
        ConfigService::EXECUTION,
        execution(disabled_tools),
        "mutation:seed-exec",
    );
}

/// A provider that runs a hook before a chosen `stream` call.
///
/// This is the only way to change the world between two calls of the same turn: the
/// loop's second request follows the first tool result, so patching there is patching
/// while the turn is running.
struct HookedProvider {
    inner: Arc<ScriptedProvider>,
    calls: AtomicUsize,
    hook: Box<dyn Fn(usize) + Send + Sync>,
}

impl Provider for HookedProvider {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        self.inner.model_limits()
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        self.inner.model_capabilities()
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        let ordinal = self.calls.fetch_add(1, Ordering::SeqCst) + 1;
        (self.hook)(ordinal);
        self.inner.stream(request, sink, cancel)
    }
}

/// Applies one execution-document save exactly once, whatever calls it how often.
struct PatchOnce {
    service: ConfigService,
    document: Value,
    mutation: String,
    done: AtomicBool,
}

impl PatchOnce {
    fn apply(&self) {
        if self.done.swap(true, Ordering::SeqCst) {
            return;
        }
        save(
            &self.service,
            ConfigService::EXECUTION,
            self.document.clone(),
            &self.mutation,
        );
    }
}

/// A broker that answers `Allow`, optionally saving a revocation first.
///
/// This is the "somebody answered the ask, then the operator took it away" window: the
/// approval is real, and it is older than the revocation.
struct PatchingBroker {
    patch: Option<Arc<PatchOnce>>,
}

impl ApprovalBroker for PatchingBroker {
    fn request<'a>(&'a self, _request: ApprovalRequest) -> BoxFut<'a, ApprovalReply> {
        Box::pin(async move {
            if let Some(patch) = &self.patch {
                patch.apply();
            }
            ApprovalReply {
                reason: None,
                responder_connection_id: None,
                decision: ApprovalDecision::Allow,
                responded_at: pet_kernel::time::now_rfc3339_millis(),
                responded_by: pet_kernel::event::RespondedBy::User,
            }
        })
    }
}

fn interactive_config(root: &std::path::Path, workspace: &std::path::Path) -> HarnessConfig {
    let mut config = HarnessConfig::new(root, workspace);
    config.profile_id = "profile:w11".to_string();
    // An interactive, answerable turn: an `ask` can be answered, so the approval cases test
    // the revocation and not the absence of a human.
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config
}

fn control(patch: Option<Arc<PatchOnce>>) -> TurnControl {
    TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(PatchingBroker { patch }),
        steering: Arc::new(SharedSteering::new()),
    }
}

/// The panel's own answer, through the same entry point the product calls.
///
/// The session id is part of the snapshot, so the comparison is "the panel's answer for
/// this session" against "this session's turn" — passing `None` would compare snapshots of
/// two different sessions and the difference would be the fixture's, not the wiring's.
fn panel_snapshot(harness: &Harness, session: &str) -> Value {
    harness
        .config_port()
        .expect("the harness owns its configuration")
        .describe(Some(session))
        .expect("describe")
}

fn request_audit_rows(harness: &Harness) -> Vec<AuditEntry> {
    let mut rows: Vec<AuditEntry> = harness
        .store()
        .audit_log(500)
        .expect("audit log")
        .into_iter()
        .filter(|entry| {
            entry.kind == "runtime_snapshot" && entry.detail["stage"] == json!("request")
        })
        .collect();
    rows.reverse();
    rows
}

fn tool_names(request: &ProviderRequest) -> Vec<String> {
    let mut names: Vec<String> = request.tools.iter().map(|tool| tool.name.clone()).collect();
    names.sort();
    names
}

fn system_text(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .filter(|message| matches!(message.role, Role::System))
        .map(|message| message.text.clone())
        .collect::<Vec<String>>()
        .join("\n")
}

fn write_call(path: &str, content: &str) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.write".to_string(),
        arguments: json!({"path": path, "content": content}),
        delay_ms: None,
    }])
}

fn exec_call() -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "exec.run".to_string(),
        arguments: json!({"program": "python", "args": ["-c", "print(1)"]}),
        delay_ms: None,
    }])
}

// ---------------------------------------------------------------------------
// ① ② ③: a save reaches the next turn's tools, prompt and digest
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_narrowing_save_reaches_the_next_turn_s_tools_prompt_and_digest() {
    let root = temp_root("next-turn");
    let workspace = root.join("workspace");
    seed_documents(&root, json!([]));
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("first answer"),
        ScriptedTurn::text("second answer"),
    ])));
    let harness = Harness::open(interactive_config(&root, &workspace))
        .expect("the harness opens")
        .with_provider(provider.clone());

    let identity = harness.instance_identity().with_turn("turn:t1");
    harness
        .run_once(
            identity,
            "submission:s1",
            &json!({"text": "one"}),
            control(None),
        )
        .await
        .expect("the first turn runs");
    let first_request = provider.last_request().expect("the provider was called");
    let first_tools = tool_names(&first_request);
    assert!(
        first_tools.iter().any(|name| name == "exec.run"),
        "nothing is withheld yet: {first_tools:?}"
    );
    assert!(
        !system_text(&first_request).contains("- Tools the operator denied: exec.run"),
        "the prompt must not name a denial that does not exist"
    );
    let first_digest = request_audit_rows(&harness)
        .last()
        .map(|row| row.detail["digest"].clone())
        .expect("the request left an audit row");

    // The operator takes command execution away in the stored document.
    let service = ConfigService::new(harness.store().clone());
    save(
        &service,
        ConfigService::EXECUTION,
        execution(json!(["exec.run"])),
        "mutation:narrow",
    );
    let session = harness.instance_identity().session_id;
    let panel = panel_snapshot(&harness, &session);
    let panel_digest = panel["digest"].clone();
    assert_ne!(
        panel_digest, first_digest,
        "the panel's digest follows the document"
    );
    assert!(
        !panel["offeredTools"]
            .as_array()
            .expect("offeredTools is a list")
            .iter()
            .any(|name| name == &json!("exec.run")),
        "the panel's snapshot withholds the tool: {panel}"
    );

    let identity = harness.instance_identity().with_turn("turn:t2");
    harness
        .run_once(
            identity,
            "submission:s2",
            &json!({"text": "two"}),
            control(None),
        )
        .await
        .expect("the second turn runs");
    let second_request = provider.last_request().expect("the provider was called");
    let second_tools = tool_names(&second_request);
    assert!(
        !second_tools.iter().any(|name| name == "exec.run"),
        "a tool the operator denied must not be attached to the request: {second_tools:?}"
    );
    assert!(
        system_text(&second_request).contains("- Tools the operator denied: exec.run"),
        "the prompt has to name the denial the wire applies: {}",
        system_text(&second_request)
    );
    let second_digest = request_audit_rows(&harness)
        .last()
        .map(|row| row.detail["digest"].clone())
        .expect("the second request left an audit row");
    assert_ne!(
        second_digest, first_digest,
        "the request's digest follows the same save"
    );
    assert_eq!(
        second_digest, panel_digest,
        "the turn and the panel must read one snapshot, not two descriptions"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn every_model_request_records_the_snapshot_it_was_taken_under() {
    let root = temp_root("audit");
    let workspace = root.join("workspace");
    seed_documents(&root, json!(["exec.run"]));
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("answer"),
    ])));
    let harness = Harness::open(interactive_config(&root, &workspace))
        .expect("the harness opens")
        .with_provider(provider.clone());
    let identity = harness.instance_identity().with_turn("turn:audit");
    harness
        .run_once(
            identity,
            "submission:audit",
            &json!({"text": "hello"}),
            control(None),
        )
        .await
        .expect("the turn runs");

    let rows = request_audit_rows(&harness);
    assert_eq!(rows.len(), 1, "one request, one row: {rows:?}");
    let detail = &rows[0].detail;
    for key in [
        "digest",
        "configRevision",
        "connectionsRevision",
        "policyRevision",
        "registryRevision",
        "offeredTools",
        "withheldTools",
        "turnId",
        "requestId",
    ] {
        assert!(
            detail.get(key).is_some(),
            "the request's record must carry {key}: {detail}"
        );
    }
    assert_eq!(
        detail["configRevision"],
        json!(1),
        "the row names the stored document revision it was taken from"
    );
    assert_eq!(
        detail["withheldTools"],
        json!([{"name": "exec.run", "reason": pet_permission::user_deny_rule_id("exec.run")}]),
        "the withheld list carries the exact rule the dispatch will refuse with"
    );
    assert_eq!(
        panel_snapshot(&harness, &harness.instance_identity().session_id)["digest"],
        detail["digest"],
        "the panel and the request name the same snapshot"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// ④: a revocation is immediate
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_revocation_between_two_calls_stops_the_second_one() {
    let root = temp_root("revoke-mid");
    let workspace = root.join("workspace");
    seed_documents(&root, json!([]));
    // The provider saves the revocation before its second answer: by then the first call
    // has run and the second has not been dispatched yet.
    let slot: Arc<std::sync::Mutex<Option<Arc<PatchOnce>>>> = Arc::new(std::sync::Mutex::new(None));
    let hook_slot = slot.clone();
    let provider = Arc::new(HookedProvider {
        inner: Arc::new(ScriptedProvider::new(Script::new(vec![
            write_call("first.txt", "FIRST"),
            write_call("second.txt", "SECOND"),
            ScriptedTurn::text("done"),
        ]))),
        calls: AtomicUsize::new(0),
        hook: Box::new(move |ordinal: usize| {
            if ordinal == 2 {
                if let Some(patch) = hook_slot.lock().expect("patch cell").as_ref() {
                    patch.apply();
                }
            }
        }),
    });
    let harness = Harness::open(interactive_config(&root, &workspace))
        .expect("the harness opens")
        .with_provider(provider.clone() as Arc<dyn Provider>);
    *slot.lock().expect("patch cell") = Some(Arc::new(PatchOnce {
        service: ConfigService::new(harness.store().clone()),
        document: execution(json!(["fs.write"])),
        mutation: "mutation:revoke".to_string(),
        done: AtomicBool::new(false),
    }));

    let identity = harness.instance_identity().with_turn("turn:revoke");
    let session = identity.session_id.clone();
    let branch = identity.branch_id.clone();
    harness
        .run_once(
            identity,
            "submission:revoke",
            &json!({"text": "write two files"}),
            control(None),
        )
        .await
        .expect("the turn runs");

    assert_eq!(
        std::fs::read_to_string(workspace.join("first.txt")).expect("the first write landed"),
        "FIRST",
        "the first call ran before the revocation and stays on disk"
    );
    assert!(
        !workspace.join("second.txt").exists(),
        "the second call must not start once the capability was taken away"
    );
    let events = harness
        .store()
        .read_recent_events(&session, &branch, 500)
        .expect("events");
    let refused: Vec<String> = events
        .iter()
        .filter(|event| event.category == pet_kernel::event::Category::ToolResult)
        .filter_map(|event| serde_json::to_string(&event.payload).ok())
        .filter(|text| text.contains("\"outcome\":\"not_started\""))
        .collect();
    assert_eq!(
        refused.len(),
        1,
        "exactly the second call was refused: {refused:?}"
    );
    assert!(
        refused[0].contains("permission_denied"),
        "the refusal is the permission layer's, not a failed prepare: {}",
        refused[0]
    );
    // And the record says a decision was taken against a newer generation than the turn
    // started under.
    let dispatch = harness
        .store()
        .audit_log(500)
        .expect("audit log")
        .into_iter()
        .rfind(|row| row.kind == "runtime_snapshot" && row.detail["stage"] == json!("dispatch"))
        .expect("the revocation is on the record");
    assert!(
        dispatch.detail["livePolicyRevision"].as_u64().unwrap_or(0) > 1,
        "the row names the generation the decision was taken against: {:?}",
        dispatch.detail
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_revocation_during_the_approval_stops_the_side_effect_it_approved() {
    // A human says yes, and the operator takes the capability away while that answer is in
    // flight: the approval is real and older than the revocation, so nothing may start. The
    // broker is where the save lands, which is exactly the window the exec-point re-read
    // exists for.
    let root = temp_root("revoke-approval");
    let workspace = root.join("workspace");
    seed_documents(&root, json!([]));
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        write_call("approved.txt", "APPROVED"),
        ScriptedTurn::text("done"),
    ])));
    let harness = Harness::open(interactive_config(&root, &workspace))
        .expect("the harness opens")
        .with_provider(provider.clone());
    let patch = Arc::new(PatchOnce {
        service: ConfigService::new(harness.store().clone()),
        document: execution(json!(["fs.write"])),
        mutation: "mutation:revoke-during-approval".to_string(),
        done: AtomicBool::new(false),
    });
    let identity = harness.instance_identity().with_turn("turn:approval");
    harness
        .run_once(
            identity,
            "submission:approval",
            &json!({"text": "write one file"}),
            control(Some(patch)),
        )
        .await
        .expect("the turn runs");

    assert!(
        !workspace.join("approved.txt").exists(),
        "an approval granted before the revocation cannot start the side effect"
    );
    let dispatch = harness
        .store()
        .audit_log(500)
        .expect("audit log")
        .into_iter()
        .rfind(|row| row.kind == "runtime_snapshot" && row.detail["stage"] == json!("dispatch"))
        .expect("the revocation is on the record");
    assert!(
        dispatch.detail["livePolicyRevision"].as_u64().unwrap_or(0) > 1,
        "the record names the generation the side effect was refused under: {:?}",
        dispatch.detail
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// ④: a widening is not retroactive
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_widening_save_does_not_reach_the_turn_that_is_already_running() {
    // The turn starts with command execution withheld. Mid-turn the operator grants it back
    // and the model asks for it anyway: the turn was told its tools when it started, so the
    // call is refused and the request's `tools` array never grows.
    let root = temp_root("widen");
    let workspace = root.join("workspace");
    seed_documents(&root, json!(["exec.run"]));
    let slot: Arc<std::sync::Mutex<Option<Arc<PatchOnce>>>> = Arc::new(std::sync::Mutex::new(None));
    let hook_slot = slot.clone();
    let provider = Arc::new(HookedProvider {
        inner: Arc::new(ScriptedProvider::new(Script::new(vec![
            exec_call(),
            ScriptedTurn::text("done"),
        ]))),
        calls: AtomicUsize::new(0),
        hook: Box::new(move |ordinal: usize| {
            // Before the first answer: the snapshot is already taken, and the call has not
            // been asked for yet. This is the window where a widening could reach a turn.
            if ordinal == 1 {
                if let Some(patch) = hook_slot.lock().expect("patch cell").as_ref() {
                    patch.apply();
                }
            }
        }),
    });
    let harness = Harness::open(interactive_config(&root, &workspace))
        .expect("the harness opens")
        .with_provider(provider.clone() as Arc<dyn Provider>);
    *slot.lock().expect("patch cell") = Some(Arc::new(PatchOnce {
        service: ConfigService::new(harness.store().clone()),
        document: execution(json!([])),
        mutation: "mutation:widen".to_string(),
        done: AtomicBool::new(false),
    }));

    let identity = harness.instance_identity().with_turn("turn:widen");
    let session = identity.session_id.clone();
    let branch = identity.branch_id.clone();
    harness
        .run_once(
            identity,
            "submission:widen",
            &json!({"text": "run a program"}),
            control(None),
        )
        .await
        .expect("the turn runs");

    let last = provider.inner.last_request().expect("a request");
    let names = tool_names(&last);
    assert!(
        !names.iter().any(|name| name == "exec.run"),
        "a widening save must not add a tool to a turn already running: {names:?}"
    );
    let events = harness
        .store()
        .read_recent_events(&session, &branch, 500)
        .expect("events");
    let refused: Vec<String> = events
        .iter()
        .filter(|event| event.category == pet_kernel::event::Category::ToolResult)
        .filter_map(|event| serde_json::to_string(&event.payload).ok())
        .filter(|text| text.contains("\"outcome\":\"not_started\""))
        .collect();
    assert_eq!(
        refused.len(),
        1,
        "the call that was never offered did not start: {refused:?}"
    );
    assert!(
        refused[0].contains("was not offered by this turn's snapshot"),
        "the refusal has to say it was never offered, so it cannot be read as a failed          prepare: {}",
        refused[0]
    );
    let _ = std::fs::remove_dir_all(&root);
}
