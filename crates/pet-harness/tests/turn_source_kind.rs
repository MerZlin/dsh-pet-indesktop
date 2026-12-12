//! A turn's `sourceKind` is a fact about the submission, not about the process.
//!
//! `LoopConfig::source_kind` is one value per process. Reading the event's
//! `sourceKind` off it meant every turn the process ran was recorded under the same
//! transport, whatever actually submitted it: a UI submission was logged as `cli` as
//! soon as the process had been configured that way, and the event could not be used
//! to tell where a turn came from.
//!
//! The two cases here are the whole contract: a submitter that can name its transport
//! is recorded as that, and a submitter that cannot (`None`) falls back to the
//! configured default instead of getting a value invented for it.

use std::path::PathBuf;
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::ports::{AcceptanceReceipt, PermissionMode};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, SourceKind};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::{Store, StoreOptions};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-turn-source-kind-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &std::path::Path) -> String {
    pet_kernel::paths::display_path(path)
}

struct Fixture {
    root: PathBuf,
    store: Store,
    runner: TurnRunner,
    identity: Identity,
}

/// The process default is `cli`: the fallback these tests are contrasting against.
fn fixture(label: &str) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:turn-source-kind",
        1,
    ))
    .expect("store opens");
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    // One text turn; the script repeats its last turn once exhausted, so the second
    // turn below is served by the same script.
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("done"),
    ])));
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        mode: PermissionMode::NonInteractive,
        source_kind: SourceKind::Cli,
        ..LoopConfig::default()
    };
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        pet_tools::test_registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config,
    );
    let identity = Identity::new(
        "profile:test",
        "instance:turn-source-kind",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    );
    Fixture {
        root,
        store,
        runner,
        identity,
    }
}

impl Fixture {
    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn accept(
        &self,
        identity: &Identity,
        submission_id: &str,
        payload: &Value,
    ) -> AcceptanceReceipt {
        let dedup = DedupKey::from_identity(identity, submission_id);
        match self
            .store
            .accept_submission(
                &dedup,
                payload,
                &format!("receipt:{}", submission_id.replace(':', "-")),
                None,
            )
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        }
    }

    /// One submission for an explicit turn, stating (or declining to state) its transport.
    fn request(
        &self,
        turn_id: &str,
        submission_id: &str,
        text: &str,
        source_kind: Option<SourceKind>,
    ) -> TurnRequest {
        let identity = self.identity.clone().with_turn(turn_id);
        let payload = json!({"text": text});
        let receipt = self.accept(&identity, submission_id, &payload);
        TurnRequest {
            identity,
            submission_id: submission_id.to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind,
            host_system: None,
            content: text.to_string(),
            verification: None,
            attachments: Vec::new(),
        }
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    /// The `user_intent` payload this submission produced.
    fn intent_payload(&self, submission_id: &str) -> Value {
        let intents: Vec<Value> = self
            .events()
            .into_iter()
            .filter(|event| event.category == Category::UserIntent)
            .map(|event| event.payload)
            .collect();
        intents
            .iter()
            .find(|payload| payload["submissionId"] == submission_id)
            .unwrap_or_else(|| panic!("no user_intent for {submission_id} in {intents:?}"))
            .clone()
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_records_the_transport_its_submitter_stated() {
    let fixture = fixture("stated");
    let request = fixture.request(
        "turn:t1",
        "submission:ui1",
        "the person typed this in the window",
        Some(SourceKind::Ui),
    );
    fixture
        .runner
        .run_turn(request, fixture.control())
        .await
        .expect("turn runs");

    // The process is configured `cli`; the submission said `ui`, and the event says
    // what the submission said.
    let payload = fixture.intent_payload("submission:ui1");
    assert_eq!(payload["sourceKind"], "ui", "{payload}");
    assert_eq!(payload["intentKind"], "user_message", "{payload}");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_that_does_not_state_its_transport_falls_back_to_the_configured_default() {
    let fixture = fixture("unstated");
    let request = fixture.request(
        "turn:t1",
        "submission:plain1",
        "the person typed this too",
        None,
    );
    fixture
        .runner
        .run_turn(request, fixture.control())
        .await
        .expect("turn runs");

    let payload = fixture.intent_payload("submission:plain1");
    assert_eq!(payload["sourceKind"], "cli", "{payload}");
    fixture.cleanup();
}

/// Both paths inside **one** process: the point of the change is that the transport
/// varies per turn, which a single valued process config could not express.
#[tokio::test(flavor = "multi_thread")]
async fn two_turns_in_one_process_record_their_own_transports() {
    let fixture = fixture("mixed");
    for (turn_id, submission_id, text, source_kind) in [
        (
            "turn:t1",
            "submission:ui1",
            "from the window",
            Some(SourceKind::Ui),
        ),
        ("turn:t2", "submission:plain1", "from nowhere", None),
    ] {
        let request = fixture.request(turn_id, submission_id, text, source_kind);
        fixture
            .runner
            .run_turn(request, fixture.control())
            .await
            .expect("turn runs");
    }

    assert_eq!(fixture.intent_payload("submission:ui1")["sourceKind"], "ui");
    assert_eq!(
        fixture.intent_payload("submission:plain1")["sourceKind"],
        "cli"
    );
    fixture.cleanup();
}
