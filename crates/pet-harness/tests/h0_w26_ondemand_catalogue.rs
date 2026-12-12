//! N04 point ⑦ / W26: the on-demand catalogue must not get in the way of an ordinary task.
//!
//! What "on-demand catalogue" is in *this* build, read from the source rather than from the
//! name: a request carries one declaration per tool the turn offers
//! (`crates/pet-loop/src/lib.rs:3667` — `offered_declarations`, filtered by the snapshot's
//! `offered_tools` and by nothing else), and one of the offered tools is a **catalogue**.
//! `skill.list` answers with the metadata rows of the documents installed under the
//! workspace's `.agents/skills`, and `skill.read` hands over the body of exactly one of them
//! (`crates/pet-tools/src/skills.rs:14` — "the catalog is metadata; the body is loaded on
//! demand"). That is the on-demand shape the ruling means: the directory is cheap and always
//! available, the content is a second call the model makes when it decides it needs it.
//!
//! There is deliberately no third mechanism to test: nothing in this build replaces the
//! declarations of ordinary tools with a directory of them, and no switch turns such a
//! replacement on. So the two questions this file asks are the two the ruling asks —
//!
//!   1. with the catalogue in place, does an ordinary task (read one file, answer) still
//!      finish, and does the request show the catalogue actually being used the on-demand
//!      way (row first, body only after `skill.read`)?
//!   2. with the catalogue's declarations withheld by the operator's own switch, does the
//!      same task still finish — so the difference between the two is the declaration shape
//!      and not whether work can be done at all?
//!
//! Everything here is measured from the request bodies the loop actually sent.

use std::path::PathBuf;
use std::sync::Arc;

use pet_kernel::event::TerminalState;
use pet_kernel::ports::{PermissionMode, VerifyMode};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, IntentKind};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider};
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

/// The installed skill. Its three facts are asserted separately because they travel by
/// different routes: the name addresses the row, the description is what the catalogue
/// carries *instead of* the body, and the body may only arrive from `skill.read`.
const SKILL_NAME: &str = "plain-notes";
const SKILL_DESCRIPTION: &str = "how this workspace keeps its notes";
const SKILL_BODY: &str = "NOTES-STYLE-MARKER: notes are one line each, oldest first.";

/// The file the ordinary task reads. The answer the task needs is inside the content, so
/// "the file was really read" is a substring of the conversation rather than a claim about
/// what the model meant to do.
const NOTES_FILE: &str = "notes.txt";
const NOTES_BODY: &str = "2026-11-16 the number you are looking for is 42";
const TASK_TEXT: &str = "Read notes.txt and tell me the number it holds.";
const ANSWER: &str = "The file says the number is 42.";

/// Whether this turn can see the on-demand catalogue, and what follows from that.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Catalogue {
    /// Installed: the workspace holds one skill, so `skill.list` has a row to answer with and
    /// `skill.read` has a body to hand over — on demand, in that order.
    Installed,
    /// Withheld: the operator denied the two catalogue tools **by name**. That is the one
    /// production switch that changes this turn's declaration set (`PolicyConfig::denied_tools`
    /// → `withhold_reason` → the snapshot's `withheld_tools` → `offered_declarations`), and it
    /// is what "the catalogue is not there" means for a turn: not a catalogue that fails, but
    /// no catalogue in the request at all. There is no skills directory either.
    Withheld,
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    catalogue: Catalogue,
}

impl Fixture {
    fn new(label: &str, catalogue: Catalogue) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-ondemand-catalogue-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::write(workspace.join(NOTES_FILE), format!("{NOTES_BODY}\n"))
            .expect("the file the task reads");

        let turns = match catalogue {
            Catalogue::Installed => {
                // The on-demand order, spelled out: list the directory, read *one* body,
                // then do the ordinary task the user actually asked for.
                let dir = workspace.join(".agents").join("skills").join("plain-notes");
                std::fs::create_dir_all(&dir).expect("skills directory");
                std::fs::write(
                    dir.join("SKILL.md"),
                    format!(
                        "---\nname: {SKILL_NAME}\ndescription: {SKILL_DESCRIPTION}\nversion: 1\n\
                         ---\n{SKILL_BODY}\n"
                    ),
                )
                .expect("the installed skill");
                json!([
                    {"toolCalls": [{"name": "skill.list", "arguments": {}}],
                     "finishReason": "tool_use"},
                    {"toolCalls": [{"name": "skill.read", "arguments": {"name": SKILL_NAME}}],
                     "finishReason": "tool_use"},
                    {"toolCalls": [{"name": "fs.read", "arguments": {"path": NOTES_FILE}}],
                     "finishReason": "tool_use"},
                    {"text": ANSWER, "finishReason": "stop"},
                ])
            }
            Catalogue::Withheld => json!([
                {"toolCalls": [{"name": "fs.read", "arguments": {"path": NOTES_FILE}}],
                 "finishReason": "tool_use"},
                {"text": ANSWER, "finishReason": "stop"},
            ]),
        };
        let script = Script::from_json(
            &json!({
                "providerId": "test-scripted",
                "modelId": "test-model",
                "limits": {"contextWindow": 131_072, "maxOutputTokens": 8_192},
                "turns": turns,
            })
            .to_string(),
        )
        .expect("script parses");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:ondemand",
            1,
        ))
        .expect("store opens");
        Fixture {
            root,
            workspace,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            identity: Identity::new(
                "profile:test",
                "instance:ondemand",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            catalogue,
        }
    }

    async fn run(&self) -> TurnReport {
        let argv: Vec<String> = if cfg!(windows) {
            ["cmd", "/c", "exit 0"]
        } else {
            ["sh", "-c", "exit 0"]
        }
        .iter()
        .map(|part| part.to_string())
        .collect();
        let payload = json!({
            "text": TASK_TEXT,
            "verification": {
                "command": argv,
                "cwd": pet_kernel::paths::display_path(&self.workspace),
                "expectExitCode": 0,
            },
        });
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        let request = TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:sub1".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: TASK_TEXT.to_string(),
            verification: Some(pet_kernel::VerifySpec {
                mode: VerifyMode::Command,
                command: argv,
                cwd: self.workspace.clone(),
                expect_exit_code: 0,
                expect_file: None,
                expect_digest: None,
                artifacts: Vec::new(),
            }),
            attachments: Vec::new(),
        };
        let config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        let mut policy =
            PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&self.workspace), 1)
                .journal_root(&pet_kernel::paths::display_path(&self.root.join("store")));
        if self.catalogue == Catalogue::Withheld {
            // The operator's own statement, not a test-only knob: the same list a settings
            // page writes into `deniedTools`, read by the same `withhold_reason` the dispatch
            // refuses a call with.
            policy.denied_tools = vec!["skill.list".to_string(), "skill.read".to_string()];
        }
        let runner = TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            policy,
            Arc::new(ProcessVerifier::new()),
            config,
        );
        runner
            .run_turn(
                request,
                TurnControl {
                    cancel: CancelToken::new(),
                    display: Arc::new(NullDisplay),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                },
            )
            .await
            .expect("the turn runs")
    }

    /// The last request the loop sent, as JSON: by the last round it carries the whole
    /// conversation, which is what makes "the row came before the body" checkable from one
    /// request instead of from a provider that records every one.
    fn last_request(&self) -> Value {
        let request = self.provider.last_request().expect("a request was sent");
        serde_json::to_value(&request).expect("request serializes")
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

/// The declarations the request carries, in wire order.
fn tool_names(request: &Value) -> Vec<String> {
    request["tools"]
        .as_array()
        .cloned()
        .unwrap_or_default()
        .iter()
        .filter_map(|declaration| declaration["name"].as_str().map(str::to_string))
        .collect()
}

/// One declaration by name, so the assertion can be about its shape rather than its presence.
fn declaration<'a>(request: &'a Value, name: &str) -> Option<&'a Value> {
    request["tools"]
        .as_array()?
        .iter()
        .find(|declaration| declaration["name"] == json!(name))
}

/// Every message's text, in order, with each message's index kept: the order is the fact
/// under test (a catalogue row before a body), not just the presence of both.
fn message_texts(request: &Value) -> Vec<String> {
    request["messages"]
        .as_array()
        .cloned()
        .unwrap_or_default()
        .iter()
        .map(|message| match &message["text"] {
            Value::String(text) => text.clone(),
            other => other.to_string(),
        })
        .collect()
}

fn every_text(request: &Value) -> String {
    message_texts(request).join("\n")
}

/// Index of the first message carrying `needle`, or `None`.
fn first_message_with(texts: &[String], needle: &str) -> Option<usize> {
    texts.iter().position(|text| text.contains(needle))
}

// ---------------------------------------------------------------------------
// 1. The catalogue in place: the ordinary task still finishes, and the catalogue is used
//    the on-demand way while it does.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn an_ordinary_task_completes_with_the_on_demand_catalogue_in_place() {
    let fixture = Fixture::new("installed", Catalogue::Installed);
    let report = fixture.run().await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "a turn that lists a catalogue, reads one body and then reads a file is still an \
         ordinary task: {:?}",
        report.reason_codes
    );
    assert!(
        report.answer.contains("42"),
        "the answer comes from the file this turn read: {:?}",
        report.answer
    );

    let request = fixture.last_request();
    let names = tool_names(&request);

    // The declaration shape the catalogue has on the wire: it is a pair of *tools*, not a
    // prompt section — listing needs one and reading a body needs the other, and both have to
    // carry real parameter schemas or the model could not call them.
    for name in ["skill.list", "skill.read", "fs.read"] {
        let declared = declaration(&request, name).unwrap_or_else(|| {
            panic!("{name} must be declared for the catalogue to be usable at all: {names:?}")
        });
        assert_eq!(
            declared["parameters"]["type"], "object",
            "{name} must carry a parameter schema, not a bare name: {declared}"
        );
        assert!(
            declared["description"]
                .as_str()
                .map(|text| !text.trim().is_empty())
                .unwrap_or(false),
            "{name} must say what it is for: {declared}"
        );
    }

    let texts = message_texts(&request);
    let all = texts.join("\n");

    // The catalogue itself reached the model: a metadata row with the description the author
    // wrote. Without it the "directory" would be a tool the model has no reason to call.
    let catalogue_at = first_message_with(&texts, SKILL_DESCRIPTION).unwrap_or_else(|| {
        panic!("the catalogue row must reach the model, description and all: {all}")
    });
    assert!(
        texts[catalogue_at].contains(SKILL_NAME),
        "the row is addressed by the name `skill.read` takes: {}",
        texts[catalogue_at]
    );
    assert!(
        texts[catalogue_at].contains("sha256:"),
        "the row carries the digest of the version it describes: {}",
        texts[catalogue_at]
    );

    // On demand means the body waits for its own call. The message that carried the row must
    // not have carried the body, and the body must arrive later than that row.
    assert!(
        !texts[catalogue_at].contains(SKILL_BODY),
        "the catalogue must stay metadata: a listing that ships the body is not a directory: {}",
        texts[catalogue_at]
    );
    let body_at = first_message_with(&texts, SKILL_BODY)
        .unwrap_or_else(|| panic!("the body must arrive once skill.read is called: {all}"));
    assert!(
        body_at > catalogue_at,
        "the body arrived at message {body_at}, before the row at {catalogue_at} — on demand is \
         an order, not just a capability"
    );

    // And the ordinary task's own evidence, which is what the whole file is about.
    assert!(
        all.contains(NOTES_BODY),
        "the file the user asked about must have been read inside this same turn: {all}"
    );
    let notes_at = first_message_with(&texts, NOTES_BODY).expect("checked just above");
    assert!(
        notes_at > body_at,
        "the file is read after the catalogue work, which is the order this fixture scripts"
    );

    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 2. The control: the same task, the catalogue's declarations withheld.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn the_same_task_completes_when_the_catalogue_declarations_are_withheld() {
    let fixture = Fixture::new("withheld", Catalogue::Withheld);
    let report = fixture.run().await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "the same read-and-answer task must finish with the catalogue withheld too: {:?}",
        report.reason_codes
    );
    assert!(
        report.answer.contains("42"),
        "the answer comes from the file either way: {:?}",
        report.answer
    );

    let request = fixture.last_request();
    let names = tool_names(&request);

    // The difference between the two fixtures is exactly here, in the declaration shape: the
    // operator's deny removes the declarations from the request instead of leaving two tools
    // on the wire that every call would then refuse.
    for withheld in ["skill.list", "skill.read"] {
        assert!(
            !names.contains(&withheld.to_string()),
            "{withheld} was denied by the operator, so it must not be offered: {names:?}"
        );
    }
    assert!(
        names.iter().any(|name| name == "fs.read"),
        "the tool the ordinary task needs is untouched by that switch: {names:?}"
    );

    let all = every_text(&request);

    // A declaration that silently disappeared would read to the model as a build that never
    // had it, and it would ask again. The prompt states the denial and by whose decision.
    assert!(
        all.contains("Tools the operator denied"),
        "the prompt must say the tool was denied rather than never existing: {all}"
    );
    assert!(
        all.contains("skill.list"),
        "the denial names the tool: {all}"
    );

    // The work still happened: this is the same task as the first fixture, not a shorter one.
    assert!(
        all.contains(NOTES_BODY),
        "the file was read in the withheld run too: {all}"
    );

    fixture.cleanup();
}
