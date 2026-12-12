//! D4.5-A3: a tool child does not inherit the harness environment, and a credential a
//! tool happens to print never reaches the record, the next request or the UI.
//!
//! Two independent leaks, one fixture:
//!
//! 1. `exec.run` used to spawn with the harness's whole environment, so an approved
//!    `cmd`/`powershell`/`python` could print the provider key
//!    (`DSH_PET_HARNESS_API_KEY`) or any `*_SECRET` the operator exported. The child is
//!    now spawned with an explicit, non-sensitive allow-list (`pet_kernel::exec_env`),
//!    and this test reads the child's own environment back.
//! 2. Tool output is quoted in three more places (the durable event, the blob, the next
//!    provider request and the UI). A program that prints a credential-shaped string must
//!    come back redacted, with the fact that something was hidden kept visible.
//!
//! The scripted provider plays the model, so the `exec.run` calls happen for certain; the
//! assertions read the store (the record a client sees afterwards) and the provider's own
//! request log, not the tool's self-report.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::Category;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{
    ApprovalBroker, ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider};
use pet_store::{Store, StoreOptions};

/// The marker the harness process carries as its provider key. Nothing a child prints
/// may contain it.
const ENV_MARKER: &str = "sk-d45-env-marker-0123456789abcdef";
/// An operator's own variable, named the way people name them.
const USER_MARKER: &str = "d45-user-value-42";
/// A credential-shaped string a program prints **by itself** (not from its environment).
const PRINTED_MARKER: &str = "sk-d45-printed-marker-fedcba9876543210";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-execenv-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// The script the model plays: dump the environment (child and grandchild), print a
/// credential-shaped string, then answer.
fn script_text(printed_path: &str) -> String {
    json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": [
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {"name": "exec.run",
                     "arguments": {"program": "cmd", "args": ["/c", "set"]}},
                    {"name": "exec.run",
                     "arguments": {"program": "cmd", "args": ["/c", "cmd", "/c", "set"]}},
                ],
            },
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {"name": "exec.run",
                     "arguments": {"program": "cmd",
                                   "args": ["/c", printed_path]}},
                ],
            },
            {"text": "done", "finishReason": "stop"},
        ],
    })
    .to_string()
}

struct Fixture {
    root: PathBuf,
    store: Store,
    runner: TurnRunner,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
}

fn fixture(label: &str) -> Fixture {
    // The credential is in a file the program prints: the model's own arguments stay
    // ordinary, so this fixture measures the *output* path rather than "the model typed a
    // secret into the command".

    // The harness process carries the provider key in its environment — that is how the
    // provider adapter reads it, and it is exactly what must not reach a tool child.
    std::env::set_var("DSH_PET_HARNESS_API_KEY", ENV_MARKER);
    std::env::set_var("MY_OWN_SECRET", USER_MARKER);

    let root = temp_root(label);
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("printed.txt"), PRINTED_MARKER).expect("printed note");
    std::fs::write(
        workspace.join("print.cmd"),
        "@type \"%~dp0printed.txt\"

",
    )
    .expect("print script");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:execenv",
        1,
    ))
    .expect("store opens");
    let mut policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    // The interpreter hard guard asks by default; answering it is the operator's explicit
    // grant (`--allow-interpreters` in production). This fixture is about what the child
    // inherits, not about whether it may run at all.
    policy.allow_interpreters = true;
    let script = Script::from_json(&script_text(&display(&workspace.join("print.cmd"))))
        .expect("the script parses");
    let provider = Arc::new(ScriptedProvider::new(script));
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        interactive: false,
        ui_available: false,
        mode: PermissionMode::NonInteractive,
        ..LoopConfig::default()
    };
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config,
    );
    let identity = Identity::new(
        "profile:test",
        "instance:execenv",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1");
    Fixture {
        root,
        store,
        runner,
        provider,
        identity,
    }
}

impl Fixture {
    fn payloads(&self, category: Category) -> Vec<Value> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
            .iter()
            .filter(|event| event.category == category)
            .map(|event| event.payload.clone())
            .collect()
    }

    fn all_event_text(&self) -> String {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
            .iter()
            .map(|event| serde_json::to_string(&event.payload).unwrap_or_default())
            .collect::<Vec<_>>()
            .join("\n")
    }

    fn last_request_text(&self) -> String {
        self.provider
            .last_request()
            .map(|request| serde_json::to_string(&request).unwrap_or_default())
            .unwrap_or_default()
    }

    /// The recorded output of an operation: a tool result carries a blob reference, so
    /// the assertions read the blob the record points at — that is what a client (and the
    /// next provider request) actually sees.
    fn tool_output_text(&self, payload: &Value) -> String {
        let mut text = serde_json::to_string(payload).unwrap_or_default();
        if let Some(digest) = payload["outputRef"]["digest"].as_str() {
            match self.store.get_blob(digest) {
                Ok(bytes) => {
                    text.push_str(&String::from_utf8_lossy(&bytes));
                }
                Err(error) => panic!("the recorded output blob is unreadable: {error}"),
            }
        }
        text
    }

    fn tool_outputs(&self) -> Vec<String> {
        self.payloads(Category::ToolResult)
            .iter()
            .map(|payload| self.tool_output_text(payload))
            .collect()
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

async fn run(fixture: &Fixture, approvals: Arc<dyn ApprovalBroker>) -> pet_loop::TurnReport {
    let payload = json!({"text": "dump the environment, then print a credential-shaped string"});
    let dedup = pet_kernel::DedupKey::from_identity(&fixture.identity, "submission:sub1");
    let receipt = match fixture
        .store
        .accept_submission(&dedup, &payload, "receipt:r1", None)
        .expect("accept")
    {
        pet_kernel::AcceptOutcome::New(receipt) | pet_kernel::AcceptOutcome::Duplicate(receipt) => {
            receipt
        }
        pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity: fixture.identity.clone(),
        submission_id: "submission:sub1".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "dump the environment, then print a credential-shaped string".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals,
        steering: Arc::new(SharedSteering::new()),
    };
    fixture
        .runner
        .run_turn(request, control)
        .await
        .expect("the turn runs to a terminal")
}

#[tokio::test(flavor = "multi_thread")]
async fn a_tool_child_does_not_inherit_the_harness_environment() {
    let fixture = fixture("env");
    let _ = run(
        &fixture,
        Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
    )
    .await;

    let results = fixture.tool_outputs();
    assert!(
        results.len() >= 2,
        "the scripted model's exec calls were never recorded; categories: {:?}",
        fixture
            .store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
            .iter()
            .map(|event| event.category)
            .collect::<Vec<_>>()
    );
    let child = results[0].clone();
    // The child ran at all: the allow-list must not break a normal Windows tool.
    assert!(
        child.to_lowercase().contains("systemroot"),
        "the child lost the environment it needs to run: {}",
        child.chars().take(200).collect::<String>()
    );
    assert!(
        child.contains("PATH=") || child.contains("Path="),
        "PATH must survive the allow-list: {}",
        child.chars().take(200).collect::<String>()
    );
    // …and it does not see the harness key or the operator's own variable.
    assert!(
        !child.contains(ENV_MARKER),
        "the harness provider key reached an exec child ({} bytes of output)",
        child.len()
    );
    assert!(
        !child.contains(USER_MARKER),
        "an operator variable reached an exec child ({} bytes of output)",
        child.len()
    );
    // The grandchild (`cmd /c cmd /c set`) inherits the same cleaned environment.
    let grandchild = results[1].clone();
    assert!(!grandchild.contains(ENV_MARKER), "a grandchild saw the key");
    assert!(
        !grandchild.contains(USER_MARKER),
        "a grandchild saw the operator variable"
    );

    let events = fixture.all_event_text();
    let requests = fixture.last_request_text();
    for text in [&events, &requests] {
        assert!(
            !text.contains(ENV_MARKER),
            "the key reached the record/provider request"
        );
        assert!(
            !text.contains(USER_MARKER),
            "an operator variable reached the record/provider request"
        );
    }
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_credential_a_program_prints_comes_back_redacted_and_says_so() {
    let fixture = fixture("printed");
    let _ = run(
        &fixture,
        Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
    )
    .await;

    let results = fixture.tool_outputs();
    let hidden = results
        .iter()
        .find(|text| text.contains("credential-shaped"))
        .cloned()
        .unwrap_or_else(|| {
            panic!(
                "nothing was redacted; tool results (truncated): {}",
                results
                    .iter()
                    .map(|text| text.chars().take(160).collect::<String>())
                    .collect::<Vec<_>>()
                    .join(" | ")
            )
        });
    assert!(
        !hidden.contains(PRINTED_MARKER),
        "a credential-shaped string the program printed reached the record: {hidden}"
    );
    let events = fixture.all_event_text();
    assert!(
        !events.contains(PRINTED_MARKER),
        "a printed credential reached the durable record; offending event: {}",
        events
            .lines()
            .find(|line| line.contains(PRINTED_MARKER))
            .map(|line| line.chars().take(600).collect::<String>())
            .unwrap_or_default()
    );
    assert!(
        !fixture.last_request_text().contains(PRINTED_MARKER),
        "a printed credential reached the next provider request"
    );
    fixture.cleanup();
}
