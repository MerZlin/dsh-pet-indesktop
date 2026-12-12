//! A tool result's `outputDigest` says what the tool's output bytes were — and only
//! that.
//!
//! `contracts/events.schema.json::payloadToolResult` has carried `outputDigest` from the
//! start, and the loop wrote `None` into it on every result: the tool layer computed the
//! digest, `ToolExecution::output_digest` held it, and `close_operation` dropped it. A
//! reader could therefore point at the output blob and had no recorded way to say which
//! bytes it was supposed to hold.
//!
//! Two fields are easy to confuse, so the tests keep them apart on purpose:
//!
//! * `outputDigest` is about the **tool's output bytes** — the bytes at `outputRef`;
//! * the cancel/reconcile records' `resultDigest` is about the **result record** — the
//!   canonical digest of the whole `tool_result` payload, which changes when any field
//!   of the record changes.
//!
//! A tool that recorded no bytes records no digest. Claiming the digest of nothing would
//! make "the output was empty" and "there was no output" look the same.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::ports::PermissionMode;
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

impl Fixture {
    /// The script is built from the fixture's own workspace: the paths it names have to
    /// be the ones the sandbox allows.
    fn new(label: &str, build: impl FnOnce(&Path) -> Vec<ScriptedTurn>) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-tool-digest-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:tool-digest",
            1,
        ))
        .expect("store opens");
        let turns = build(&workspace);
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(Script::new(turns))),
            identity: Identity::new(
                "profile:test",
                "instance:tool-digest",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            workspace,
        }
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }

    async fn run(&self, text: &str) -> pet_loop::TurnReport {
        let payload = json!({"text": text});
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
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: None,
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
        let runner = TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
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

    fn tool_results(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
            .into_iter()
            .filter(|event| event.category == Category::ToolResult)
            .collect()
    }
}

fn call(name: &str, arguments: Value) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: name.to_string(),
        arguments,
        delay_ms: None,
    }])
}

/// Every successful tool that recorded bytes records the digest of exactly those bytes,
/// the same digest the blob at `outputRef` carries, and never the digest of its result
/// record.
#[tokio::test(flavor = "multi_thread")]
async fn a_tool_result_digests_the_output_bytes_it_recorded() {
    let fixture = Fixture::new("three-tools", |workspace| {
        let file = workspace.join("note.txt");
        vec![
            call(
                "fs.write",
                json!({"path": display(&file), "content": "hello digest"}),
            ),
            call("fs.read", json!({"path": display(&file)})),
            call("fs.list", json!({"path": display(workspace)})),
            ScriptedTurn::text("done"),
        ]
    });
    let report = fixture.run("write, read and list").await;
    assert_eq!(report.tool_executions, 3, "{:?}", report.reason_codes);

    let results = fixture.tool_results();
    assert_eq!(results.len(), 3, "three calls, three results");
    for event in results {
        let payload = &event.payload;
        let digest = payload
            .get("outputDigest")
            .and_then(|value| value.as_str())
            .unwrap_or_else(|| {
                panic!(
                    "a tool that recorded bytes has a digest for them, so the result \
                     says which bytes they were: {payload}"
                )
            });
        let reference = payload
            .get("outputRef")
            .expect("the recorded bytes are in a blob");
        assert_eq!(
            reference["digest"], digest,
            "outputDigest describes the bytes at outputRef"
        );
        let bytes = fixture
            .store
            .get_blob(digest)
            .expect("the digest names a blob this store holds");
        assert_eq!(
            pet_kernel::canonical::sha256_digest(&bytes),
            digest,
            "the digest is the digest of those bytes"
        );
        // The other digest a reader meets: the canonical digest of this whole result
        // record. Different field, different meaning.
        let result_digest =
            pet_kernel::canonical::payload_digest(payload).expect("the record digests");
        assert_ne!(
            result_digest, digest,
            "the result-record digest and the output-bytes digest are two different facts"
        );
    }
    fixture.cleanup();
}

/// A tool that recorded nothing records no digest.
///
/// The counterexample: a call that never started (unknown tool name) has no output, so
/// `outputDigest` must be absent rather than the digest of empty bytes — those two would
/// render identically in a report and mean opposite things.
#[tokio::test(flavor = "multi_thread")]
async fn a_tool_that_recorded_no_output_records_no_digest() {
    let fixture = Fixture::new("no-output", |_workspace| {
        vec![
            call("no.such.tool", json!({})),
            ScriptedTurn::text("that tool does not exist"),
        ]
    });
    let _ = fixture.run("call a tool that does not exist").await;
    let results = fixture.tool_results();
    let payload = results
        .first()
        .map(|event| event.payload.clone())
        .expect("the refusal is still a recorded result");
    assert_eq!(payload["outcome"], json!("not_started"), "{payload}");
    assert!(
        payload.get("outputDigest").is_none(),
        "a call with no output has no output digest: {payload}"
    );
    assert!(
        payload.get("outputRef").is_none(),
        "a call with no output has no output blob: {payload}"
    );
    fixture.cleanup();
}
