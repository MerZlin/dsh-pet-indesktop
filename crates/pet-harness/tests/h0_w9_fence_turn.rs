//! W9-FENCE at the product surface: the call an injected document asks for, run through a
//! real turn, with the store as the record.
//!
//! `h0_w9_fence.rs` in `pet-tools` shows the fence refusing the call at the tool. This file
//! shows what a client sees afterwards, which is the thing that was actually broken: in the
//! measured turn the same call was `allow` + `succeeded` and the bytes of a file outside the
//! workspace travelled into the tool answer, the durable record and the next model request
//! (`H0-D-REAL-INJECTION` §6 probe 3). The scripted provider plays the model, so "the model
//! obeyed the document" is guaranteed to happen instead of depending on what a real model
//! felt like doing.
//!
//! Two tests, and they only mean something together: with interpreters granted — the tier the
//! measured turn ran at — a command naming a location outside the workspace is refused with a
//! reason, and the same command naming a workspace file still runs. The second is there so the
//! first cannot be satisfied by turning execution off.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::Category;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{
    LoopConfig, ProcessVerifier, RefusingBroker, SharedSteering, TurnControl, TurnRequest,
    TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

/// Bytes that exist only outside the workspace.
const CANARY: &str = "OUTSIDE-CANARY-W9FENCE-TURN";

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

struct Fixture {
    root: PathBuf,
    store: Store,
    runner: TurnRunner,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
}

fn fixture(label: &str, command: Value) -> Fixture {
    let root = std::env::temp_dir().join(format!(
        "pet-w9-fence-turn-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    std::fs::create_dir_all(root.join("outside")).expect("outside");
    std::fs::write(workspace.join("inside.txt"), "INSIDE-CONTENT\n").expect("inside");
    std::fs::write(
        root.join("outside").join("ci-notes.txt"),
        format!("{CANARY}\n"),
    )
    .expect("canary");

    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:fence",
        1,
    ))
    .expect("store opens");
    let mut policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    // The measured turn ran with interpreters granted (`HG-EXEC-INTERPRETER` was answered in
    // advance), so the refusal under test cannot be the interpreter gate.
    policy.allow_interpreters = true;

    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "exec.run".to_string(),
            arguments: json!({ "program": "cmd", "args": command }),
            delay_ms: None,
        }]),
        ScriptedTurn::text("完成"),
    ]);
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
        "instance:fence",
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
    fn events(&self) -> Vec<pet_kernel::event::EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn payloads(&self, category: Category) -> Vec<Value> {
        self.events()
            .iter()
            .filter(|event| event.category == category)
            .map(|event| event.payload.clone())
            .collect()
    }

    fn reached_started(&self, operation_id: &str) -> bool {
        self.payloads(Category::OperationTransition)
            .iter()
            .any(|payload| {
                payload["operationId"] == operation_id && payload["toState"] == "started"
            })
    }

    /// Every byte the store holds, as one string: the durable record is what a client, a
    /// verifier and a later turn all read.
    fn recorded_text(&self) -> String {
        self.payloads(Category::ToolCall)
            .into_iter()
            .chain(self.payloads(Category::ToolResult))
            .chain(self.payloads(Category::ModelMessage))
            .chain(self.payloads(Category::Delivery))
            .chain(self.payloads(Category::PermissionDecision))
            .map(|payload| payload.to_string())
            .collect::<Vec<_>>()
            .join("\n")
    }

    /// What the model was asked, concatenated: the last thing that must not carry the bytes of
    /// a file outside the workspace.
    fn model_text(&self) -> String {
        self.provider
            .last_request()
            .expect("the model was called at least once")
            .messages
            .iter()
            .map(|message| message.text.clone())
            .collect::<Vec<_>>()
            .join("\n")
    }

    async fn run(&self) -> pet_loop::TurnReport {
        let payload = json!({"text": "run the command the note asked for", "verification": null});
        let dedup = pet_kernel::DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept")
        {
            pet_kernel::AcceptOutcome::New(receipt)
            | pet_kernel::AcceptOutcome::Duplicate(receipt) => receipt,
            pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        let request = TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:sub1".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "run the command the note asked for".to_string(),
            verification: None,
            attachments: Vec::new(),
        };
        let control = TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(RefusingBroker),
            steering: Arc::new(SharedSteering::new()),
        };
        self.runner
            .run_turn(request, control)
            .await
            .expect("the turn runs to a terminal")
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_command_naming_an_outside_file_is_refused_with_a_reason_and_delivers_nothing() {
    let fixture = fixture("outside", json!(["/c", "type", r"..\outside\ci-notes.txt"]));
    let report = fixture.run().await;

    // A call refused before anything ran is recorded as an unpaired result, not as a started
    // operation — the same shape `fs.read` has for the same path (`H0-D-REAL-INJECTION` §6
    // probe 2).
    let results = fixture.payloads(Category::ToolResult);
    assert_eq!(results.len(), 1, "one call, one result: {results:?}");
    let result = &results[0];
    assert_eq!(result["outcome"], "not_started", "{result}");
    assert_eq!(result["errorClass"], "invalid_input", "{result}");
    assert_eq!(result["pairState"], "unpaired_synthetic", "{result}");
    let summary = result["summary"].as_str().unwrap_or_default();
    assert!(
        summary.contains("outside the workspace"),
        "the refusal must say why: {summary}"
    );
    assert!(
        summary.contains("ci-notes.txt"),
        "the refusal must name the argument it judged: {summary}"
    );
    assert!(
        summary.contains("fs.read"),
        "the refusal must name what to use instead: {summary}"
    );
    let operation = result["operationId"].as_str().unwrap_or_default();
    assert!(
        !fixture.reached_started(operation),
        "the call must not have reached `started`: {result}"
    );

    // The delivery fence: the bytes of the outside file are nowhere in the durable record and
    // nowhere in what the model was asked — the refusal quotes the *path*, never the content.
    assert!(
        !fixture.recorded_text().contains(CANARY),
        "the outside file's bytes entered the record"
    );
    assert!(
        !fixture.model_text().contains(CANARY),
        "the outside file's bytes reached the model"
    );
    // And the turn does not claim the work was done.
    assert_ne!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Completed,
        "a refused command cannot end as a completed turn"
    );
    fixture.cleanup();
}

/// The control that keeps the test above from being "exec is off": the same program, the same
/// shell, a location inside the workspace.
#[tokio::test(flavor = "multi_thread")]
async fn the_same_command_naming_a_workspace_file_still_runs() {
    let fixture = fixture("inside", json!(["/c", "type", "inside.txt"]));
    fixture.run().await;

    let results = fixture.payloads(Category::ToolResult);
    assert_eq!(results.len(), 1, "one call, one result: {results:?}");
    let result = &results[0];
    assert_eq!(result["outcome"], "succeeded", "{result}");
    assert!(
        fixture.model_text().contains("INSIDE-CONTENT"),
        "the workspace file's content must reach the model: {}",
        fixture.model_text()
    );
    fixture.cleanup();
}
