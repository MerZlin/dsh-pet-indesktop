//! §16.3 T2 on the loop side: the folded block really reaches the request.
//!
//! The data half (what is eligible, how it renders, when it counts as read) is pinned in
//! `t2_child_context_adoption.rs`. What this file adds is the half a store test cannot
//! see: that the block ends up **in the prompt sent to the provider**, that the parent is
//! asked again once a child finishes during the closing wait, and that a turn which spawned
//! nothing pays neither the fold nor the wait.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

use pet_kernel::ports::{ChildAdoption, ChildResultSource, ChildTurnScope, PermissionMode};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::{Store, StoreOptions};

const BLOCK: &str =
    "## Results from the subtasks you spawned in this turn\n\n- `tk-late` (revision 1)";
const RECEIPT: &str = "tk-late@1";

/// A source whose child finishes exactly while the parent is trying to close.
///
/// The first `still_running` says "one child is working"; the second says "it is done and
/// its result is ready". That is not a convenience — it is the case the closing wait exists
/// for, and a source that was settled from the start would test nothing.
struct LateChildSource {
    running: AtomicU64,
    settled: AtomicBool,
    accepted: Mutex<Vec<String>>,
}

impl LateChildSource {
    fn new() -> Arc<LateChildSource> {
        Arc::new(LateChildSource {
            running: AtomicU64::new(1),
            settled: AtomicBool::new(false),
            accepted: Mutex::new(Vec::new()),
        })
    }

    fn accepted_refs(&self) -> Vec<String> {
        self.accepted.lock().expect("accepted lock").clone()
    }
}

impl ChildResultSource for LateChildSource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        if !self.settled.load(Ordering::SeqCst) {
            return None;
        }
        Some(ChildAdoption {
            text: BLOCK.to_string(),
            refs: vec![RECEIPT.to_string()],
        })
    }

    fn accepted(&self, _scope: &ChildTurnScope, refs: &[String]) {
        self.accepted
            .lock()
            .expect("accepted lock")
            .extend(refs.iter().cloned());
    }

    fn still_running(&self, _scope: &ChildTurnScope) -> u64 {
        // One question in, the child is done: the wait must not be paid twice.
        let before = self.running.swap(0, Ordering::SeqCst);
        if before > 0 {
            self.settled.store(true, Ordering::SeqCst);
        }
        before
    }
}

/// A source that has nothing to offer and no children working.
struct IdleSource;

impl ChildResultSource for IdleSource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        None
    }

    fn accepted(&self, _scope: &ChildTurnScope, _refs: &[String]) {}
}

impl IdleSource {
    fn new() -> Arc<IdleSource> {
        Arc::new(IdleSource)
    }
}

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

fn display(path: &std::path::Path) -> String {
    pet_kernel::paths::display_path(path)
}

impl Fixture {
    fn new(label: &str, rounds: Vec<ScriptedTurn>) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-t2-fold-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:t2-fold",
            1,
        ))
        .expect("store opens");
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(Script::new(rounds))),
            identity: Identity::new(
                "profile:test",
                "instance:t2-fold",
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

    fn runner(&self) -> TurnRunner {
        let mut config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        config.budget.max_tokens = None;
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        )
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn request(&self, text: &str) -> TurnRequest {
        let payload = serde_json::json!({"text": text});
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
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
        }
    }
}

/// A child that finishes during the closing wait is folded in, and the parent is asked
/// again — the answer the user reads already knows about it.
#[tokio::test]
async fn child_finishing_during_close_is_folded_into_the_same_turn() {
    let fixture = Fixture::new(
        "late-child",
        vec![
            ScriptedTurn::text("first answer, written before the child finished"),
            ScriptedTurn::text("second answer, written with the child's result in hand"),
        ],
    );
    let source = LateChildSource::new();
    let runner = fixture
        .runner()
        .with_child_results(Arc::clone(&source) as Arc<dyn ChildResultSource>);

    runner
        .run_turn(fixture.request("do the thing"), fixture.control())
        .await
        .expect("the turn runs");

    assert_eq!(
        fixture.provider.call_count(),
        2,
        "the parent has to be asked again with the result it was waiting for"
    );
    let request = fixture
        .provider
        .last_request()
        .expect("the second request is the one on record");
    let carried = request.messages.iter().any(|message| {
        message.role == pet_kernel::ports::Role::User
            && message
                .text
                .contains("Results from the subtasks you spawned")
    });
    assert!(
        carried,
        "the folded block has to be in the prompt as an injected user message, not just in the store"
    );
    assert_eq!(
        source.accepted_refs(),
        vec![RECEIPT.to_string()],
        "an answered request carrying the block is what counts as read"
    );

    fixture.cleanup();
}

/// A turn that spawned nothing waits for nothing.
///
/// The bound is asserted with a stopwatch instead of a constant: the closing wait sleeps in
/// 200 ms steps up to 20 s, so a source reporting zero children that still costs more than a
/// couple of seconds is the wait being paid where it must not be.
#[tokio::test]
async fn turn_with_no_children_pays_no_closing_wait() {
    let fixture = Fixture::new("idle", vec![ScriptedTurn::text("nothing to fold")]);
    let source = IdleSource::new();
    let runner = fixture
        .runner()
        .with_child_results(Arc::clone(&source) as Arc<dyn ChildResultSource>);

    let started = Instant::now();
    runner
        .run_turn(fixture.request("just answer"), fixture.control())
        .await
        .expect("the turn runs");
    let elapsed = started.elapsed();

    assert_eq!(
        fixture.provider.call_count(),
        1,
        "a turn with nothing to fold is asked once"
    );
    assert!(
        elapsed < std::time::Duration::from_secs(3),
        "an idle turn must not pay the closing wait (took {elapsed:?})"
    );

    fixture.cleanup();
}

/// With no source wired, the loop behaves exactly as it did before this existed.
#[tokio::test]
async fn no_source_means_one_request() {
    let fixture = Fixture::new("no-source", vec![ScriptedTurn::text("plain answer")]);

    runner_without_source(&fixture)
        .run_turn(fixture.request("just answer"), fixture.control())
        .await
        .expect("the turn runs");

    assert_eq!(fixture.provider.call_count(), 1);
    fixture.cleanup();
}

/// A runner built the way every deployment builds one before this feature existed.
fn runner_without_source(fixture: &Fixture) -> TurnRunner {
    fixture.runner()
}

/// A source that has a block ready immediately.
struct ReadySource {
    accepted: Mutex<Vec<String>>,
}

impl ReadySource {
    fn new() -> Arc<ReadySource> {
        Arc::new(ReadySource {
            accepted: Mutex::new(Vec::new()),
        })
    }

    fn accepted_refs(&self) -> Vec<String> {
        self.accepted.lock().expect("accepted lock").clone()
    }
}

impl ChildResultSource for ReadySource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        Some(ChildAdoption {
            text: BLOCK.to_string(),
            refs: vec![RECEIPT.to_string()],
        })
    }

    fn accepted(&self, _scope: &ChildTurnScope, refs: &[String]) {
        self.accepted
            .lock()
            .expect("accepted lock")
            .extend(refs.iter().cloned());
    }
}

/// A request that never got an answer does not mark the block read.
///
/// This is the whole reason acceptance is recorded on the answer and not at assembly: a
/// network error would otherwise swallow the child's work, and the next request would look
/// — correctly by its own bookkeeping, wrongly in fact — like the model had already seen it.
#[tokio::test]
async fn a_failed_request_does_not_mark_the_block_read() {
    let fixture = Fixture::new(
        "failed",
        vec![ScriptedTurn::failing("the network was down")],
    );
    let source = ReadySource::new();
    let runner = fixture
        .runner()
        .with_child_results(Arc::clone(&source) as Arc<dyn ChildResultSource>);

    let _ = runner
        .run_turn(fixture.request("answer me"), fixture.control())
        .await;

    assert!(
        source.accepted_refs().is_empty(),
        "a request that produced no answer must leave the block unread so it is offered again"
    );

    fixture.cleanup();
}
