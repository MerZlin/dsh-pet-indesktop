//! R1B: one service entry that takes a user message back — stop, prove, fork — and the real
//! request that follows it.
//!
//! What this file pins, in the order the design states it:
//!
//! * a **finished** turn is forked straight away: the answer carries the new branch, the cut and
//!   the anchor, and the anchor's text digest so the product can refill the composer;
//! * a **running** turn is stopped through the existing entry point first, and nothing is
//!   appended until the claim says the execution is gone — a turn that cannot be proven stopped
//!   gets `not_quiescent` and **zero** records written;
//! * identity and ownership are checked before any stop: a recall that names no turn, another
//!   branch's message, an answer instead of a message, or the wrong turn is refused;
//! * asking twice names the same branch (the id is a function of the four facts that define the
//!   request) and leaves one record;
//! * a late record on the old branch stays there, and a compaction below the anchor is still
//!   inherited — both through the branch id this service produced, not through a branch the test
//!   named itself;
//! * the **real** request on the new branch (a loopback OpenAI-compatible endpoint, no mocking of
//!   the provider) carries the prefix before the anchor plus the edited input, and nothing the
//!   person took back.
//!
//! What it does not claim (R2): the product's draft/attachments restore, the old Python engine,
//! and any file rewind. A message recall never touches files, and this file asserts that the
//! service writes no rewind record either.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::{Category, CompactionReason, EventEnvelope};
use pet_kernel::ports::{
    BoxFut, ModelLimits, Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink,
    Usage,
};
use pet_kernel::{CancelToken, Identity};
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::NewEvent;

const SESSION: &str = "session:recall-rpc";
const BRANCH: &str = "branch:main";

/// A window big enough that nothing folds on its own: the only cut in a prompt is the one the log
/// states.
const WIDE: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-recall-rpc-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

struct Fixture {
    root: PathBuf,
    harness: Arc<Harness>,
    /// The gate provider's request counter, when this fixture installed one; otherwise a private
    /// counter nobody advances.
    provider_calls: Arc<AtomicUsize>,
}

impl Fixture {
    fn new(label: &str) -> Fixture {
        Fixture::with_provider(
            label,
            Arc::new(ScriptedProvider::new(
                Script::new(
                    (0..12)
                        .map(|index| ScriptedTurn::text(&format!("answer {index}")))
                        .collect(),
                )
                .with_limits(WIDE),
            )),
            |_| {},
        )
    }

    fn with_provider(
        label: &str,
        provider: Arc<dyn Provider>,
        tweak: impl FnOnce(&mut HarnessConfig),
    ) -> Fixture {
        let root = temp_root(label);
        let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
        config.profile_id = "profile:recall-rpc".to_string();
        config.instance_id = "instance:recall-rpc".to_string();
        config.instance_epoch = 1;
        config.loop_config.mode = pet_kernel::PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        tweak(&mut config);
        let harness = Arc::new(
            Harness::open(config)
                .expect("the harness opens")
                .with_workflow(ApprovalPolicy::Allow)
                .with_provider(provider),
        );
        Fixture {
            root,
            harness,
            provider_calls: Arc::new(AtomicUsize::new(0)),
        }
    }

    fn identity(&self, branch: &str) -> Identity {
        Identity::new(
            "profile:recall-rpc",
            "instance:recall-rpc",
            1,
            "backend:local-harness",
            SESSION,
            branch,
        )
    }

    /// Runs one turn to its terminal and answers with the turn id the harness granted.
    async fn run_turn(&self, branch: &str, submission: &str, text: &str) -> String {
        let identity = self.identity(branch);
        let payload = json!({ "text": text });
        let receipt =
            match pet_rpc::Backend::accept(&*self.harness, &identity, submission, &payload, None)
                .expect("accept")
            {
                pet_kernel::AcceptOutcome::New(receipt)
                | pet_kernel::AcceptOutcome::Duplicate(receipt) => receipt,
                other => panic!("unexpected accept outcome: {other:?}"),
            };
        let turn_id =
            pet_rpc::Backend::start_turn(&*self.harness, &identity, &receipt, submission, &payload)
                .expect("the turn starts")
                .expect("the harness names its turn");
        self.wait_idle(branch).await;
        turn_id
    }

    /// The same fixture, watching a gate provider's request counter.
    fn with_gate(
        label: &str,
        gate: &Arc<GateProvider>,
        tweak: impl FnOnce(&mut HarnessConfig),
    ) -> Fixture {
        let mut fixture = Fixture::with_provider(label, gate.clone(), tweak);
        fixture.provider_calls = Arc::clone(&gate.calls);
        fixture
    }

    /// Accepts and starts a turn, without waiting for it to finish.
    fn start_turn(&self, branch: &str, submission: &str, text: &str) -> String {
        let identity = self.identity(branch);
        let payload = json!({ "text": text });
        let receipt =
            match pet_rpc::Backend::accept(&*self.harness, &identity, submission, &payload, None)
                .expect("accept")
            {
                pet_kernel::AcceptOutcome::New(receipt)
                | pet_kernel::AcceptOutcome::Duplicate(receipt) => receipt,
                other => panic!("unexpected accept outcome: {other:?}"),
            };
        pet_rpc::Backend::start_turn(&*self.harness, &identity, &receipt, submission, &payload)
            .expect("the turn starts")
            .expect("the harness names its turn")
    }

    /// Waits until the provider has been entered at least `calls` times: request number `calls`
    /// is then really on the wire.
    async fn wait_calls(&self, calls: usize, timeout: Duration) {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if self.provider_calls.load(Ordering::SeqCst) >= calls {
                return;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        panic!(
            "the provider was entered {} time(s), fewer than {calls}",
            self.provider_calls.load(Ordering::SeqCst)
        );
    }

    async fn wait_idle(&self, branch: &str) {
        let deadline = Instant::now() + Duration::from_secs(30);
        while Instant::now() < deadline {
            if pet_rpc::Backend::running_turn(&*self.harness, SESSION, branch).is_none() {
                return;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        panic!("the branch still claims a running turn");
    }

    /// The user record of one turn: the anchor a recall names.
    fn user_event(&self, branch: &str, turn_id: &str) -> EventEnvelope {
        self.events(branch)
            .into_iter()
            .find(|event| {
                event.category == Category::UserIntent
                    && event.identity.turn_id.as_deref() == Some(turn_id)
            })
            .unwrap_or_else(|| {
                let seen: Vec<(String, String)> = self
                    .events(branch)
                    .into_iter()
                    .map(|event| {
                        (
                            category_label(event.category).to_string(),
                            event.identity.turn_id.clone().unwrap_or_default(),
                        )
                    })
                    .collect();
                panic!("no user record for {turn_id} on {branch}; the branch holds {seen:?}")
            })
    }

    fn events(&self, branch: &str) -> Vec<EventEnvelope> {
        self.harness
            .store()
            .read_all_events(SESSION, branch)
            .expect("events")
    }

    fn branch_records(&self, branch: &str) -> Vec<EventEnvelope> {
        self.events(branch)
            .into_iter()
            .filter(|event| event.category == Category::Branch)
            .collect()
    }

    fn recall(
        &self,
        branch: &str,
        turn_id: &str,
        anchor: &str,
    ) -> BoxFut<'_, Result<pet_rpc::RecallData, pet_rpc::RpcFault>> {
        let identity = self.identity(branch).with_turn(turn_id);
        let anchor = anchor.to_string();
        Box::pin(async move { self.harness.recall_message(&identity, &anchor).await })
    }

    fn cleanup(self) {
        let Fixture { root, harness, .. } = self;
        drop(harness);
        let _ = std::fs::remove_dir_all(root);
    }
}

fn category_label(category: Category) -> &'static str {
    match category {
        Category::UserIntent => "user_intent",
        Category::ModelMessage => "model_message",
        Category::ToolCall => "tool_call",
        Category::ToolResult => "tool_result",
        Category::ContextCompaction => "context_compaction",
        Category::Branch => "branch",
        Category::TurnTerminal => "turn_terminal",
        Category::ContextProjection => "context_projection",
        other => {
            let _ = other;
            "other"
        }
    }
}

fn contract_schema(name: &str) -> Value {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
        .join(name);
    serde_json::from_str(&std::fs::read_to_string(&path).expect("schema file"))
        .expect("schema json")
}

fn assert_schema_valid(schema: &Value, instance: &Value, what: &str) {
    let validator = jsonschema::validator_for(schema).expect("schema compiles");
    let errors: Vec<String> = validator
        .iter_errors(instance)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "{what} is not schema-valid:\n{}\nvalue: {instance}",
        errors.join("\n")
    );
}

fn assert_recall_result_valid(result: &pet_rpc::RecallData) {
    let schema = contract_schema("ipc.schema.json");
    let recall_result = json!({
        "$schema": schema["$schema"],
        "$defs": schema["$defs"],
        "$ref": "#/$defs/recallResult",
    });
    let mut value = serde_json::to_value(result).expect("recall result serializes");
    value["kind"] = json!("recall");
    assert_schema_valid(&recall_result, &value, "recallResult");
}

/// The messages one turn on `branch` would send, assembled from the canonical history by the
/// same assembler the loop uses.
fn provider_messages(fixture: &Fixture, branch: &str) -> Vec<(String, String)> {
    let history = fixture
        .harness
        .store()
        .canonical_history(SESSION, branch, 4_000)
        .expect("canonical history");
    struct Blobs<'a>(&'a pet_store::Store);
    impl pet_context::BlobReader for Blobs<'_> {
        fn read_blob(&self, digest: &str) -> Option<Vec<u8>> {
            self.0.get_blob(digest).ok()
        }
    }
    let blobs = Blobs(fixture.harness.store());
    let state = pet_context::assemble(
        "you are a test assistant",
        pet_context::History {
            seed: None,
            events: &history.events,
            earlier_compaction: history.earlier_compaction.as_ref(),
            truncated_before: history.truncated_before,
        },
        None,
        &pet_context::ContextBudget::for_model(WIDE, None),
        &blobs,
        0,
    );
    state
        .messages()
        .into_iter()
        .filter(|message| !matches!(message.role, pet_kernel::ports::Role::System))
        .map(|message| {
            let role = match message.role {
                pet_kernel::ports::Role::User => "user",
                pet_kernel::ports::Role::Assistant => "assistant",
                pet_kernel::ports::Role::System => "system",
                pet_kernel::ports::Role::Tool => "tool",
            };
            (role.to_string(), message.text)
        })
        .collect()
}

// ---------------------------------------------------------------------------
// The finished turn
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_finished_turn_is_forked_at_its_message_and_the_answer_states_the_facts() {
    let fixture = Fixture::new("finished");
    let first = fixture
        .run_turn(BRANCH, "submission:one", "第一句：正事")
        .await;
    let second = fixture
        .run_turn(BRANCH, "submission:two", "第二句：打错字了")
        .await;
    let anchor = fixture.user_event(BRANCH, &second);

    let answer = fixture
        .recall(BRANCH, &second, &anchor.event_id)
        .await
        .expect("the recall runs");

    assert_eq!(answer.status, "forked");
    assert_eq!(answer.turn_id, second);
    assert!(!answer.quiescence.cancel_requested, "the turn had finished");
    assert!(
        answer.quiescence.execution_quiescent,
        "a finished turn's execution is proven stopped"
    );
    // `waitedMs` is deliberately **not** asserted here. It is a wall-clock measurement taken
    // across the recall's own reads and scheduling, not a proof that the quiescence poll loop was
    // never entered: a busy machine can stretch a finished-turn call by milliseconds without any
    // behaviour changing, and any bound tight enough to mean something would be a flaky budget
    // rather than a contract. What the completed turn really has to be is stated by facts above
    // and below — `cancelRequested=false`, a proven-stopped execution, and the fork the answer
    // names. Observing the field is the caller's business; it is not an invariant here.
    assert_eq!(answer.parent_branch_id.as_deref(), Some(BRANCH));
    assert_eq!(answer.from_turn_id.as_deref(), Some(second.as_str()));
    assert_eq!(
        answer.forked_at_sequence,
        Some(anchor.sequence - 1),
        "the cut is the record before the taken-back message"
    );
    assert!(answer.refusal.is_none());
    let stated = answer.anchor.expect("the anchor is stated");
    assert_eq!(stated.event_id, anchor.event_id);
    assert_eq!(stated.sequence, anchor.sequence);
    assert_eq!(stated.turn_id, second);
    assert!(
        stated.content_digest.is_some(),
        "the product needs the digest to read the text back"
    );
    let branch_id = answer.branch_id.clone().expect("a branch");

    // The new branch's conversation is the prefix plus nothing: no message has been sent on it
    // yet, so it reads as everything before the anchor.
    let messages = provider_messages(&fixture, &branch_id);
    assert_eq!(
        messages,
        vec![
            ("user".to_string(), "第一句：正事".to_string()),
            ("assistant".to_string(), "answer 0".to_string()),
        ],
        "the new branch inherits the prefix and not the taken-back turn"
    );
    // The old branch keeps everything, including the message that was taken back.
    assert!(fixture
        .events(BRANCH)
        .iter()
        .any(|event| event.event_id == anchor.event_id));
    // No file was touched and no rewind was recorded: a message recall is not a file undo.
    let rewind = fixture
        .harness
        .store()
        .rewind_facts(&fixture.identity(BRANCH).with_turn(&second), &second)
        .expect("rewind facts");
    assert!(
        rewind.rows.is_empty(),
        "a message recall must not write a file-undo ledger: {rewind:?}"
    );
    let _ = first;
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Identity and ownership
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn identity_and_ownership_are_checked_before_anything_is_written() {
    let fixture = Fixture::new("identity");
    let first = fixture.run_turn(BRANCH, "submission:one", "第一句").await;
    let second = fixture.run_turn(BRANCH, "submission:two", "第二句").await;
    let anchor = fixture.user_event(BRANCH, &second);
    let answer_event = fixture
        .events(BRANCH)
        .into_iter()
        .find(|event| {
            event.category == Category::ModelMessage
                && event.identity.turn_id.as_deref() == Some(second.as_str())
        })
        .expect("the answer record");

    // A recall that names no turn cannot be ownership-checked.
    let identity = fixture.identity(BRANCH);
    let fault = fixture
        .harness
        .recall_message(&identity, &anchor.event_id)
        .await
        .expect_err("no turn named");
    assert_eq!(fault.code, pet_rpc::RpcCode::InvalidParams);
    assert_eq!(
        fault.data.expect("data")["reason"],
        json!("identity_turn_missing")
    );

    // Another branch's message is somebody else's conversation.
    let fault = fixture
        .recall("branch:elsewhere", &second, &anchor.event_id)
        .await
        .expect_err("foreign anchor");
    assert_eq!(fault.code, pet_rpc::RpcCode::NotAttached);
    assert_eq!(fault.data.expect("data")["reason"], json!("anchor_foreign"));

    // An answer is not the message that was taken back.
    let fault = fixture
        .recall(BRANCH, &second, &answer_event.event_id)
        .await
        .expect_err("not a user message");
    assert_eq!(fault.code, pet_rpc::RpcCode::InvalidParams);
    assert_eq!(
        fault.data.expect("data")["reason"],
        json!("anchor_not_a_user_message")
    );

    // The message of another turn.
    let first_turn = fixture.user_event(BRANCH, &first);
    let fault = fixture
        .recall(BRANCH, &first, &anchor.event_id)
        .await
        .expect_err("anchor of another turn");
    assert_eq!(fault.code, pet_rpc::RpcCode::InvalidParams);
    assert_eq!(
        fault.data.expect("data")["reason"],
        json!("anchor_turn_mismatch")
    );
    let _ = first_turn;

    assert!(
        fixture.branch_records(BRANCH).is_empty(),
        "no refusal may leave a branch record behind"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Idempotency
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn asking_twice_names_the_same_branch_and_leaves_one_record() {
    let fixture = Fixture::new("twice");
    fixture.run_turn(BRANCH, "submission:one", "第一句").await;
    let second = fixture.run_turn(BRANCH, "submission:two", "第二句").await;
    let anchor = fixture.user_event(BRANCH, &second);

    let first = fixture
        .recall(BRANCH, &second, &anchor.event_id)
        .await
        .expect("first click");
    let again = fixture
        .recall(BRANCH, &second, &anchor.event_id)
        .await
        .expect("second click");

    // Compared field by field, not as one struct: every fact that identifies the recall must be
    // identical, while `quiescence.waitedMs` is a wall-clock measurement of *that call* and is
    // excluded from the comparison (and from any numeric assertion — see below).
    assert_eq!(first.status, "forked", "{first:?}");
    assert_eq!(again.status, first.status, "one recall, one status");
    assert_eq!(again.turn_id, first.turn_id);
    assert_eq!(
        again.branch_id, first.branch_id,
        "the same branch, not a second one"
    );
    assert_eq!(again.parent_branch_id, first.parent_branch_id);
    assert_eq!(again.from_turn_id, first.from_turn_id);
    assert_eq!(again.forked_at_sequence, first.forked_at_sequence);
    assert_eq!(again.anchor, first.anchor);
    assert_eq!(again.refusal, first.refusal);
    // The two quiescence facts are asserted **individually on each answer**, not only as "both
    // answers agree": equal-but-wrong would pass an equality check while saying the opposite of
    // what a finished turn is. The turn had already ended before either click, so neither call
    // may have asked it to stop, and both must see an execution proven stopped.
    assert!(
        !first.quiescence.cancel_requested,
        "the first click asked a finished turn to stop: {first:?}"
    );
    assert!(
        !again.quiescence.cancel_requested,
        "the second click asked a finished turn to stop: {again:?}"
    );
    assert!(
        first.quiescence.execution_quiescent,
        "the first click did not see a proven-stopped execution: {first:?}"
    );
    assert!(
        again.quiescence.execution_quiescent,
        "the second click did not see a proven-stopped execution: {again:?}"
    );
    // `waitedMs` is **not** asserted. It measures this call's own wall clock across the recall's
    // reads and scheduling, which says nothing about whether a quiescence poll loop was entered:
    // the loop is only reachable when a turn is not already proven stopped, and that is what
    // `executionQuiescent` states. A millisecond budget here would be a flaky proxy for a fact we
    // already assert directly, so the field stays observable and out of the invariants.

    assert_eq!(
        fixture.branch_records(BRANCH).len(),
        1,
        "one declaration, however many times it is asked for"
    );
    fixture.cleanup();
}

/// A recall may target a user message inherited from an ancestor. The new head cuts the
/// visible lineage at that message, so intermediate-branch records after it disappear.
#[tokio::test(flavor = "multi_thread")]
async fn an_inherited_user_message_can_be_recalled_from_the_current_head() {
    let fixture = Fixture::new("inherited-anchor");
    let _first = fixture
        .run_turn(BRANCH, "submission:one", "第一句：保留")
        .await;
    let second = fixture
        .run_turn(BRANCH, "submission:two", "第二句：保留")
        .await;
    let third = fixture
        .run_turn(BRANCH, "submission:three", "第三句：撤回")
        .await;
    let second_anchor = fixture.user_event(BRANCH, &second);
    let third_anchor = fixture.user_event(BRANCH, &third);
    let first_recall = fixture
        .recall(BRANCH, &third, &third_anchor.event_id)
        .await
        .expect("first recall");
    let branch_b = first_recall.branch_id.expect("branch b");
    fixture
        .run_turn(&branch_b, "submission:four", "第四句：新输入")
        .await;

    let inherited = fixture
        .recall(&branch_b, &second, &second_anchor.event_id)
        .await
        .expect("inherited anchor recall");
    assert_eq!(inherited.status, "forked", "{inherited:?}");
    assert_eq!(
        inherited.parent_branch_id.as_deref(),
        Some(branch_b.as_str())
    );
    assert_eq!(inherited.forked_at_sequence, Some(0), "{inherited:?}");
    let stated = inherited.anchor.clone().expect("anchor facts");
    assert_eq!(stated.event_id, second_anchor.event_id);
    assert_eq!(
        stated.sequence, second_anchor.sequence,
        "the anchor carries its lineage position"
    );
    assert_recall_result_valid(&inherited);
    let branch_c = inherited.branch_id.expect("branch c");
    let repeated = fixture
        .recall(&branch_b, &second, &second_anchor.event_id)
        .await
        .expect("repeated inherited recall");
    assert_eq!(repeated.status, "forked");
    assert_eq!(repeated.branch_id.as_deref(), Some(branch_c.as_str()));
    assert_eq!(repeated.forked_at_sequence, Some(0));
    assert_eq!(repeated.anchor, Some(stated));
    assert_eq!(
        fixture.branch_records(&branch_b).len(),
        1,
        "one inherited recall leaves one declaration on the parent it forked"
    );
    assert_eq!(
        fixture.branch_records(BRANCH).len(),
        1,
        "the ancestor that owns the anchor is never written to again"
    );

    let declaration = fixture
        .branch_records(&branch_b)
        .into_iter()
        .find(|event| event.payload["branchId"] == json!(branch_c))
        .expect("the inherited fork declaration");
    assert_eq!(
        declaration.payload["anchorBranchId"],
        json!(BRANCH),
        "{declaration:?}"
    );
    assert_eq!(
        declaration.payload["anchorSequence"],
        json!(second_anchor.sequence)
    );
    assert_eq!(
        declaration.payload["anchorLineagePosition"],
        json!(second_anchor.sequence)
    );
    assert_eq!(
        declaration.payload["lineageCut"],
        json!(second_anchor.sequence - 1)
    );
    assert_schema_valid(
        &contract_schema("events.schema.json"),
        &serde_json::to_value(&declaration).expect("declaration serializes"),
        "inherited branch fork declaration",
    );

    let _fifth = fixture
        .run_turn(&branch_c, "submission:five", "第五句：改写第二句")
        .await;
    let messages = provider_messages(&fixture, &branch_c);
    assert_eq!(
        messages,
        vec![
            ("user".to_string(), "第一句：保留".to_string()),
            ("assistant".to_string(), "answer 0".to_string()),
            ("user".to_string(), "第五句：改写第二句".to_string()),
            ("assistant".to_string(), "answer 4".to_string()),
        ],
        "the ancestor prefix before the recalled second message remains visible and the new \
         input is appended after it; the target and newer intermediate content is gone"
    );
    fixture.cleanup();
}

/// Recalling the *first* inherited message cuts at zero: nothing of the ancestor prefix survives,
/// the new head starts at lineage position 1 for its own input, and the declaration stays on the
/// parent rather than the branch that owns the anchor.
#[tokio::test(flavor = "multi_thread")]
async fn an_inherited_first_message_forks_at_zero_without_touching_the_ancestor() {
    let fixture = Fixture::new("inherited-first");
    let first = fixture
        .run_turn(BRANCH, "submission:one", "第一句：旧原话")
        .await;
    let second = fixture
        .run_turn(BRANCH, "submission:two", "第二句：保留")
        .await;
    let second_anchor = fixture.user_event(BRANCH, &second);
    let first_anchor = fixture.user_event(BRANCH, &first);
    let first_recall = fixture
        .recall(BRANCH, &second, &second_anchor.event_id)
        .await
        .expect("the parent fork");
    let branch_b = first_recall.branch_id.expect("branch b");

    let inherited = fixture
        .recall(&branch_b, &first, &first_anchor.event_id)
        .await
        .expect("the inherited first message can be taken back");
    assert_eq!(inherited.status, "forked", "{inherited:?}");
    assert_eq!(
        inherited.parent_branch_id.as_deref(),
        Some(branch_b.as_str())
    );
    assert_eq!(inherited.forked_at_sequence, Some(0), "{inherited:?}");
    let stated = inherited.anchor.clone().expect("anchor facts");
    assert_eq!(stated.event_id, first_anchor.event_id);
    assert_eq!(stated.sequence, 1);
    assert_recall_result_valid(&inherited);
    let branch_c = inherited.branch_id.expect("branch c");

    assert_eq!(fixture.branch_records(BRANCH).len(), 1);
    assert_eq!(fixture.branch_records(&branch_b).len(), 1);
    let declaration = fixture
        .branch_records(&branch_b)
        .into_iter()
        .find(|event| event.payload["branchId"] == json!(branch_c))
        .expect("the inherited fork declaration");
    assert_eq!(declaration.payload["anchorBranchId"], json!(BRANCH));
    assert_eq!(declaration.payload["anchorLineagePosition"], json!(1));
    assert_eq!(declaration.payload["lineageCut"], json!(0));
    assert_schema_valid(
        &contract_schema("events.schema.json"),
        &serde_json::to_value(&declaration).expect("declaration serializes"),
        "inherited first-message fork declaration",
    );

    let again = fixture
        .recall(&branch_b, &first, &first_anchor.event_id)
        .await
        .expect("a repeated first-message inherited recall");
    assert_eq!(again.branch_id.as_deref(), Some(branch_c.as_str()));
    assert_eq!(again.forked_at_sequence, Some(0));
    assert_eq!(again.anchor, Some(stated));
    assert_eq!(fixture.branch_records(&branch_b).len(), 1);

    assert!(
        provider_messages(&fixture, &branch_c).is_empty(),
        "cut=0 inside the inherited lineage leaves no old message before the new input"
    );
    let _third = fixture
        .run_turn(&branch_c, "submission:three", "第一句：改写")
        .await;
    assert_eq!(
        provider_messages(&fixture, &branch_c),
        vec![
            ("user".to_string(), "第一句：改写".to_string()),
            ("assistant".to_string(), "answer 2".to_string()),
        ],
        "the new branch starts with the edited first message alone"
    );
    fixture.cleanup();
}

/// A second recall, on the branch the first one produced, for the first message that branch
/// itself sent — the cut is 0 (nothing of its own is inherited) and the branch still inherits
/// *its* parent's prefix. The same entry point, no special case.
#[tokio::test(flavor = "multi_thread")]
async fn a_second_recall_on_the_new_branch_forks_at_zero_and_keeps_the_inherited_prefix() {
    let fixture = Fixture::new("consecutive");
    fixture
        .run_turn(BRANCH, "submission:one", "第一句：正事")
        .await;
    let second = fixture
        .run_turn(BRANCH, "submission:two", "第二句：打错字了")
        .await;
    let anchor = fixture.user_event(BRANCH, &second);
    let first = fixture
        .recall(BRANCH, &second, &anchor.event_id)
        .await
        .expect("the first recall");
    let first_branch = first.branch_id.clone().expect("a branch");

    // The edited message goes out on the new branch and finishes.
    let third = fixture
        .run_turn(&first_branch, "submission:three", "第二句：改好了")
        .await;
    let new_anchor = fixture.user_event(&first_branch, &third);
    assert_eq!(
        new_anchor.sequence, 1,
        "the new branch's own log starts at 1"
    );

    // Taking that one back too.
    let second_recall = fixture
        .recall(&first_branch, &third, &new_anchor.event_id)
        .await
        .expect("the second recall");
    assert_eq!(second_recall.status, "forked", "{second_recall:?}");
    let second_branch = second_recall.branch_id.clone().expect("a branch");
    assert_eq!(
        second_recall.parent_branch_id.as_deref(),
        Some(first_branch.as_str())
    );
    assert_eq!(
        second_recall.forked_at_sequence,
        Some(0),
        "none of the parent's own records are inherited, and its inherited prefix still is"
    );
    let messages = provider_messages(&fixture, &second_branch);
    assert_eq!(
        messages,
        vec![
            ("user".to_string(), "第一句：正事".to_string()),
            ("assistant".to_string(), "answer 0".to_string()),
        ],
        "the chain keeps the prefix and drops both taken-back turns: {messages:?}"
    );
    let _ = first_branch;
    fixture.cleanup();
}

/// The very first message of a **root** branch has nothing in front of it, and the contract
/// refuses to invent an anchor for it. The answer says so instead of forking one record early.
#[tokio::test(flavor = "multi_thread")]
async fn the_root_branchs_first_message_cannot_be_taken_back() {
    let fixture = Fixture::new("root-first");
    let first = fixture.run_turn(BRANCH, "submission:one", "第一句").await;
    let anchor = fixture.user_event(BRANCH, &first);
    let answer = fixture
        .recall(BRANCH, &first, &anchor.event_id)
        .await
        .expect("the call is answered");
    assert_eq!(answer.status, "anchor_unrecoverable", "{answer:?}");
    assert!(answer.quiescence.execution_quiescent);
    assert_eq!(
        answer.refusal.as_ref().expect("a reason").reason,
        "anchor_absent",
        "{answer:?}"
    );
    assert!(fixture.branch_records(BRANCH).is_empty());
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// The running turn
// ---------------------------------------------------------------------------

/// A provider whose **first** request is answered and whose later ones stream forever until they
/// are cancelled — and, in `deaf` mode, one that ignores the cancel token as well (a process
/// nobody can prove gone).
struct GateProvider {
    limits: ModelLimits,
    /// Shared with the fixture, which waits on it instead of sleeping for a fixed time.
    calls: Arc<AtomicUsize>,
    finished: AtomicBool,
    deaf: bool,
    /// How many requests are answered before the provider becomes unresponsive.
    answered: usize,
}

impl GateProvider {
    fn new(deaf: bool, answered: usize) -> Arc<GateProvider> {
        Arc::new(GateProvider {
            limits: WIDE,
            calls: Arc::new(AtomicUsize::new(0)),
            finished: AtomicBool::new(false),
            deaf,
            answered,
        })
    }
}

impl Provider for GateProvider {
    fn provider_id(&self) -> &str {
        "test-gate"
    }

    fn default_model_id(&self) -> &str {
        "test-gate-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        _sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        let call = self.calls.fetch_add(1, Ordering::SeqCst);
        Box::pin(async move {
            if call < self.answered {
                // The turning-point turns finish, so the branch has a prefix to inherit.
                return Ok(ProviderOutcome {
                    finish_reason: pet_kernel::event::FinishReason::Stop,
                    usage: Usage {
                        input_tokens: 10,
                        output_tokens: 2,
                        ..Usage::default()
                    },
                    text: "答一".to_string(),
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                });
            }
            loop {
                if !self.deaf && cancel.is_cancelled() {
                    self.finished.store(true, Ordering::SeqCst);
                    return Err(ProviderError::cancelled());
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_running_turn_is_stopped_first_and_only_then_forked() {
    let provider = GateProvider::new(false, 1);
    let fixture = Fixture::with_gate("running", &provider, |config| {
        config.recall_quiescence_window_ms = 10_000;
    });
    // The first turn finishes, so the branch has a prefix worth inheriting.
    fixture.start_turn(BRANCH, "submission:one", "第一句：正事");
    fixture.wait_idle(BRANCH).await;

    // The second turn hangs inside the provider: it is genuinely running when the recall comes.
    let second_turn = fixture.start_turn(BRANCH, "submission:two", "第二句：打错字了");
    fixture.wait_calls(2, Duration::from_secs(20)).await;
    assert_eq!(
        pet_rpc::Backend::running_turn(&*fixture.harness, SESSION, BRANCH).as_deref(),
        Some(second_turn.as_str()),
        "the second turn holds the branch"
    );

    let anchor = fixture.user_event(BRANCH, &second_turn);
    let answer = fixture
        .recall(BRANCH, &second_turn, &anchor.event_id)
        .await
        .expect("the recall runs");

    assert_eq!(answer.status, "forked", "{answer:?}");
    assert!(
        answer.quiescence.cancel_requested,
        "the turn was asked to stop through the existing entry point"
    );
    assert!(
        answer.quiescence.execution_quiescent,
        "the fork only happened after the provider said it stopped"
    );
    assert!(provider.finished.load(Ordering::SeqCst));
    // The stopped turn really is terminal, and it is the cancelled one.
    let terminal = fixture
        .harness
        .store()
        .read_turn_terminal(SESSION, BRANCH, Some(&second_turn))
        .expect("terminal read")
        .expect("the stopped turn has a terminal");
    assert_eq!(terminal.payload["terminalState"], json!("cancelled"));
    // And the new branch inherits the prefix, not the turn that was stopped.
    let branch_id = answer.branch_id.expect("a branch");
    let messages = provider_messages(&fixture, &branch_id);
    assert_eq!(
        messages,
        vec![
            ("user".to_string(), "第一句：正事".to_string()),
            ("assistant".to_string(), "答一".to_string()),
        ],
        "{messages:?}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_that_never_stops_forks_nothing() {
    let provider = GateProvider::new(true, 1);
    let fixture = Fixture::with_gate("never-stops", &provider, |config| {
        // Short enough to be a test, long enough that the poll loop really runs.
        config.recall_quiescence_window_ms = 150;
    });
    fixture.start_turn(BRANCH, "submission:one", "第一句：正事");
    fixture.wait_idle(BRANCH).await;
    let turn = fixture.start_turn(BRANCH, "submission:two", "要撤回的一句");
    fixture.wait_calls(2, Duration::from_secs(20)).await;

    let anchor = fixture.user_event(BRANCH, &turn);
    let answer = fixture
        .recall(BRANCH, &turn, &anchor.event_id)
        .await
        .expect("the call is answered, not failed");

    assert_eq!(answer.status, "not_quiescent", "{answer:?}");
    assert!(answer.quiescence.cancel_requested);
    assert!(!answer.quiescence.execution_quiescent);
    assert!(answer.quiescence.waited_ms >= 150);
    assert!(answer.branch_id.is_none(), "no branch on a refusal");
    assert!(answer.forked_at_sequence.is_none());
    let refusal = answer.refusal.expect("a refusal with a reason");
    assert!(
        refusal.reason == "not_quiescent" || refusal.reason == "turn_not_settled",
        "{refusal:?}"
    );
    assert!(!refusal.detail.is_empty());
    assert!(
        fixture.branch_records(BRANCH).is_empty(),
        "a not-quiescent recall must write nothing at all"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// After the switch
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_late_terminal_on_the_old_branch_never_reaches_the_new_one() {
    let fixture = Fixture::new("late");
    fixture.run_turn(BRANCH, "submission:one", "第一句").await;
    let second = fixture.run_turn(BRANCH, "submission:two", "第二句").await;
    let anchor = fixture.user_event(BRANCH, &second);
    let answer = fixture
        .recall(BRANCH, &second, &anchor.event_id)
        .await
        .expect("the recall runs");
    let branch_id = answer.branch_id.expect("a branch");
    let before = provider_messages(&fixture, &branch_id);

    // A straggler from the turn that was taken back lands on the branch it belongs to.
    let late_identity = fixture.identity(BRANCH).with_turn(&second);
    let written = fixture
        .harness
        .store()
        .append_events(vec![NewEvent::new(
            "event:late-answer",
            Category::ModelMessage,
            &late_identity,
            json!({
                "requestId": "request:late",
                "providerId": "test-scripted",
                "modelId": "test-model",
                "finishReason": "stop",
                "blocks": [{"kind": "text", "text": "迟到的一句：不该进入新分支"}],
            }),
        )])
        .expect("late record is appendable");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    fixture
        .harness
        .store()
        .publish_through(SESSION, BRANCH, last)
        .expect("publish");

    assert_eq!(
        provider_messages(&fixture, &branch_id),
        before,
        "the new branch's request is unchanged by a record written on the old branch"
    );
    assert!(
        fixture
            .events(BRANCH)
            .iter()
            .any(|event| event.event_id == "event:late-answer"),
        "the old branch still audits it"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_restart_reads_the_same_new_branch_and_the_same_cut() {
    let fixture = Fixture::new("restart");
    fixture.run_turn(BRANCH, "submission:one", "第一句").await;
    let second = fixture.run_turn(BRANCH, "submission:two", "第二句").await;
    let anchor = fixture.user_event(BRANCH, &second);
    let answer = fixture
        .recall(BRANCH, &second, &anchor.event_id)
        .await
        .expect("the recall runs");
    let branch_id = answer.branch_id.clone().expect("a branch");
    let before = provider_messages(&fixture, &branch_id);
    let root = fixture.root.clone();
    // The process that made the fork is gone: the store handle and the claim map are dropped,
    // so what is read below comes only from the log.
    drop(fixture.harness);
    // A fresh process: new store handle, no in-memory claim, no fork chain.
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:recall-rpc".to_string();
    config.instance_id = "instance:recall-rpc".to_string();
    config.instance_epoch = 2;
    let reopened = Arc::new(
        Harness::open(config)
            .expect("reopen")
            .with_provider(Arc::new(ScriptedProvider::new(
                Script::new(vec![ScriptedTurn::text("after restart")]).with_limits(WIDE),
            ))),
    );
    let after = Fixture {
        root,
        harness: reopened,
        provider_calls: Arc::new(AtomicUsize::new(0)),
    };
    assert_eq!(
        provider_messages(&after, &branch_id),
        before,
        "the same branch reads the same history after a restart"
    );
    // And asking again is still the same branch: the record is durable, not remembered.
    let again = after
        .recall(BRANCH, &second, &anchor.event_id)
        .await
        .expect("the recall runs again");
    assert_eq!(again.branch_id.as_deref(), Some(branch_id.as_str()));
    assert_eq!(after.branch_records(BRANCH).len(), 1);
    after.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_compaction_below_the_anchor_is_inherited_and_the_message_still_is_not_sent() {
    let fixture = Fixture::new("compaction");
    let first = fixture
        .run_turn(BRANCH, "submission:one", "很久以前的请求")
        .await;

    // A durable cut over the first turn, written the way the loop writes it (a summary blob and
    // the record that points at it). It has to sit **below** the anchor, or the fork's cut would
    // leave it behind — which is the whole point of the case.
    let plan = pet_context::CompactionPlan {
        cut_sequence: 2,
        keep_from_sequence: 3,
        summary_text: "封存：第一轮问答".to_string(),
        from_sequence: 1,
        to_sequence: 2,
        splits_tool_pair: false,
        reason: CompactionReason::Budget,
        context_revision: 1,
        previous_epoch: Some("epoch-before".to_string()),
        persisted: true,
        unread_events: 0,
        folded_events: 2,
        folded_tokens: 400,
        summary_tokens: 40,
        sections: None,
        tool_rounds_since_previous_cut: 0,
        summary_source: pet_context::SummarySource::Mechanical,
        summary_fallback: None,
    };
    let document = pet_context::summary_document(&plan);
    let blob = fixture.harness.store().put_blob(&document).expect("blob");
    let identity = fixture.identity(BRANCH).with_turn(&first);
    let written = fixture
        .harness
        .store()
        .append_events(vec![NewEvent::new(
            "event:cut1",
            Category::ContextCompaction,
            &identity,
            json!({
                "contextRevision": 1,
                "cacheEpoch": "epoch-before",
                "reason": "budget",
                "summaryRef": {
                    "blobId": format!("blob:{}", blob.digest),
                    "digest": blob.digest,
                    "totalBytes": blob.total_bytes,
                    "durability": "fsynced",
                    "reachable": true,
                },
                "eventRange": {"fromSequence": 1, "toSequence": 2},
                "losslessPointer": {"eventRangeStart": 1, "eventRangeEnd": 2},
                "splitsToolPair": false,
            }),
        )])
        .expect("compaction record");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    fixture
        .harness
        .store()
        .publish_through(SESSION, BRANCH, last)
        .expect("publish the cut");
    let _ = fixture.run_turn(BRANCH, "submission:two", "第二句").await;
    let third = fixture
        .run_turn(BRANCH, "submission:three", "要撤回的一句")
        .await;
    let anchor = fixture.user_event(BRANCH, &third);

    let answer = fixture
        .recall(BRANCH, &third, &anchor.event_id)
        .await
        .expect("the recall runs");
    let branch_id = answer.branch_id.expect("a branch");
    let history = fixture
        .harness
        .store()
        .canonical_history(SESSION, &branch_id, 4_000)
        .expect("canonical history");
    assert!(
        history
            .events
            .iter()
            .any(|event| event.event_id == "event:cut1"),
        "the cut below the anchor is inherited"
    );
    assert!(
        !history
            .events
            .iter()
            .any(|event| event.event_id == anchor.event_id),
        "the recalled message is not"
    );
    let messages = provider_messages(&fixture, &branch_id);
    let wire = messages
        .iter()
        .map(|(_, text)| text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(wire.contains("封存：第一轮问答"), "{wire}");
    assert!(!wire.contains("要撤回的一句"), "{wire}");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// The real request on the new branch
// ---------------------------------------------------------------------------

type Reply = Arc<dyn Fn(usize, &str) -> String + Send + Sync>;

/// A loopback OpenAI-compatible endpoint: one SSE answer per request, and the bodies it received.
struct Endpoint {
    base_url: String,
    bodies: Arc<Mutex<Vec<String>>>,
}

impl Endpoint {
    async fn start(reply: Reply) -> Endpoint {
        use tokio::io::AsyncWriteExt;
        use tokio::net::TcpListener;
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let address = listener.local_addr().expect("address");
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let recorded = Arc::clone(&bodies);
        let counter = Arc::new(AtomicUsize::new(0));
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let index = counter.fetch_add(1, Ordering::SeqCst);
                let recorded = Arc::clone(&recorded);
                let reply = Arc::clone(&reply);
                tokio::spawn(async move {
                    let Some((mut stream, body)) = read_request(stream).await else {
                        return;
                    };
                    recorded.lock().expect("bodies").push(body.clone());
                    let payload = reply(index, &body);
                    let response = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
                        payload.len()
                    );
                    let _ = stream.write_all(response.as_bytes()).await;
                    let _ = stream.flush().await;
                    let _ = stream.shutdown().await;
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            bodies,
        }
    }

    fn bodies(&self) -> Vec<String> {
        self.bodies.lock().expect("bodies").clone()
    }
}

async fn read_request(
    mut stream: tokio::net::TcpStream,
) -> Option<(tokio::net::TcpStream, String)> {
    use tokio::io::AsyncReadExt;
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 8_192];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return None,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = buffer.windows(4).position(|window| window == b"\r\n\r\n") {
            break at + 4;
        }
        if buffer.len() > 8 * 1024 * 1024 {
            return None;
        }
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_ascii_lowercase();
    let declared: usize = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length:"))
        .and_then(|value| value.trim().parse().ok())
        .unwrap_or(0);
    while buffer.len() < head_end + declared {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => break,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
    }
    Some((
        stream,
        String::from_utf8_lossy(&buffer[head_end..]).to_string(),
    ))
}

fn sse_answer(text: &str) -> String {
    let chunk = json!({
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "model": "loopback-model",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": null}],
    });
    let done = json!({
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "model": "loopback-model",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 12, "total_tokens": 132},
    });
    format!("data: {chunk}\n\ndata: {done}\n\ndata: [DONE]\n\n")
}

fn message_texts(body: &str) -> Vec<(String, String)> {
    let value: Value = serde_json::from_str(body).expect("the request body is JSON");
    value["messages"]
        .as_array()
        .expect("messages")
        .iter()
        .filter_map(|message| {
            let role = message["role"].as_str()?.to_string();
            let text = match &message["content"] {
                Value::String(text) => text.clone(),
                Value::Array(parts) => parts
                    .iter()
                    .filter_map(|part| part["text"].as_str())
                    .collect::<Vec<_>>()
                    .join(""),
                _ => String::new(),
            };
            Some((role, text))
        })
        .collect()
}

#[tokio::test(flavor = "multi_thread")]
async fn the_request_on_the_new_branch_carries_the_prefix_and_the_edited_input() {
    let answers = Arc::new(Mutex::new(std::collections::VecDeque::from(vec![
        "答一".to_string(),
        "答二".to_string(),
        "答三".to_string(),
    ])));
    let reply_answers = Arc::clone(&answers);
    let endpoint = Endpoint::start(Arc::new(move |_index, _body| {
        let text = reply_answers
            .lock()
            .expect("answers")
            .pop_front()
            .unwrap_or_else(|| "no script".to_string());
        sse_answer(&text)
    }))
    .await;

    let provider = Arc::new(
        pet_providers::OpenAiCompatProvider::with_key(
            pet_providers::OpenAiCompatConfig::new(
                &endpoint.base_url,
                "loopback-model",
                ModelLimits {
                    context_window: 131_072,
                    max_output_tokens: 1_024,
                },
            ),
            "sk-test-not-a-real-key",
        )
        .expect("provider"),
    );

    let fixture = Fixture::with_provider("loopback", provider, |config| {
        config.loop_config.mode = pet_kernel::PermissionMode::Interactive;
    });

    // Two turns on the original branch, with a real HTTP request each.
    fixture
        .run_turn(BRANCH, "submission:one", "第一句：正事")
        .await;
    let second = fixture
        .run_turn(BRANCH, "submission:two", "第二句：打错字了")
        .await;
    let anchor = fixture.user_event(BRANCH, &second);
    let answer = fixture
        .recall(BRANCH, &second, &anchor.event_id)
        .await
        .expect("the recall runs");
    assert_eq!(answer.status, "forked", "{answer:?}");
    let branch_id = answer.branch_id.expect("a branch");

    // The next turn runs on the new branch, through the loop and the real provider.
    let identity = fixture
        .identity(&branch_id)
        .with_turn("turn:submission-three");
    let payload = json!({ "text": "第二句：改好了" });
    let report = fixture
        .harness
        .run_once(
            identity,
            "submission:three",
            &payload,
            pet_loop::TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(pet_loop::NullDisplay),
                approvals: Arc::new(pet_loop::ScriptedBroker::new(
                    pet_loop::ApprovalDecision::Allow,
                )),
                steering: Arc::new(pet_loop::SharedSteering::new()),
            },
        )
        .await
        .expect("the turn runs");
    assert_eq!(report.answer, "答三");

    let bodies = endpoint.bodies();
    assert_eq!(bodies.len(), 3, "one request per turn: {bodies:?}");
    let messages = message_texts(&bodies[2]);
    let conversation: Vec<(String, String)> = messages
        .into_iter()
        .filter(|(role, _)| role != "system")
        .collect();
    let wire = conversation
        .iter()
        .map(|(_, text)| text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        wire.contains("第一句：正事"),
        "the prefix before the anchor is still sent: {conversation:?}"
    );
    assert!(
        wire.contains("第二句：改好了"),
        "the edited message is the live request: {conversation:?}"
    );
    assert!(
        !wire.contains("第二句：打错字了"),
        "the taken-back message reached the model: {conversation:?}"
    );
    assert!(
        !wire.contains("答二"),
        "the answer to the taken-back message reached the model: {conversation:?}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// The wire
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn the_rpc_answers_a_recall_and_the_result_matches_the_ipc_schema() {
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};

    let fixture = Fixture::new("rpc");
    fixture.run_turn(BRANCH, "submission:one", "第一句").await;
    let second = fixture.run_turn(BRANCH, "submission:two", "第二句").await;
    let anchor = fixture.user_event(BRANCH, &second);

    let server = pet_rpc::Server::new(fixture.harness.clone());
    let (client, peer) = tokio::io::duplex(1 << 20);
    let task = tokio::spawn(pet_rpc::server::serve_stream(server, peer));
    let (reader, mut writer) = tokio::io::split(client);
    let mut lines = BufReader::new(reader).lines();

    let mut identity = fixture.identity(BRANCH).with_turn(&second);
    identity.turn_id = Some(second.clone());
    let frames = vec![
        (
            1,
            "hello".to_string(),
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "transport": "windows-named-pipe",
                "features": [],
            }),
        ),
        (
            2,
            "turn.recall".to_string(),
            json!({"identity": identity.to_value(), "anchorEventId": anchor.event_id}),
        ),
        (
            3,
            "turn.recall".to_string(),
            json!({"identity": identity.to_value(), "anchorEventId": "event:not-there"}),
        ),
    ];
    let mut recalled: Option<Value> = None;
    for (id, method, params) in frames {
        writer
            .write_all(
                format!(
                    "{}\n",
                    json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params})
                )
                .as_bytes(),
            )
            .await
            .expect("write");
        loop {
            let line = tokio::time::timeout(Duration::from_secs(30), lines.next_line())
                .await
                .expect("the server answers")
                .expect("line")
                .expect("frame");
            let reply: Value = serde_json::from_str(&line).expect("json");
            if reply["id"] != id {
                continue;
            }
            if id == 2 {
                let result = reply["result"].clone();
                assert_eq!(result["kind"], json!("recall"), "{reply}");
                assert_eq!(result["status"], json!("forked"), "{reply}");
                recalled = Some(reply.clone());
            }
            if id == 3 {
                assert_eq!(reply["error"]["code"], json!(-32602), "{reply}");
                assert_eq!(
                    reply["error"]["data"]["reason"],
                    json!("anchor_missing"),
                    "{reply}"
                );
            }
            break;
        }
    }
    drop(writer);
    drop(lines);
    task.await.expect("server task").expect("serve");

    let frame = recalled.expect("the recall answered");
    // The **frame** is the contract's own shape (the schema's root is the union of request and
    // response shapes), checked with a real JSON Schema engine.
    let result = frame["result"].clone();
    let schema: Value = serde_json::from_str(
        &std::fs::read_to_string(
            PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .parent()
                .and_then(|path| path.parent())
                .expect("workspace root")
                .join("contracts")
                .join("ipc.schema.json"),
        )
        .expect("schema file"),
    )
    .expect("schema json");
    let validator = jsonschema::validator_for(&schema).expect("schema compiles");
    let errors: Vec<String> = validator
        .iter_errors(&frame)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "the recall frame is not schema-valid:\n{}\nframe: {frame}",
        errors.join("\n")
    );
    let _ = result;
    fixture.cleanup();
}

struct RuleTestProvider {
    scripted: ScriptedProvider,
    first: AtomicBool,
    entered: tokio::sync::Notify,
    release: tokio::sync::Notify,
}

impl Provider for RuleTestProvider {
    fn provider_id(&self) -> &str {
        self.scripted.provider_id()
    }
    fn default_model_id(&self) -> &str {
        self.scripted.default_model_id()
    }
    fn model_limits(&self) -> Option<ModelLimits> {
        Some(WIDE)
    }
    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            if !self.first.swap(true, Ordering::SeqCst) {
                self.entered.notify_one();
                tokio::select! {
                    _ = self.release.notified() => {},
                    _ = cancel.cancelled() => return Err(ProviderError::cancelled()),
                }
            }
            self.scripted.stream(request, sink, cancel).await
        })
    }
}

fn rule_read_script(turns: usize) -> ScriptedProvider {
    let read = ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
        name: "fs.read".into(),
        arguments: json!({"path": "probe.txt"}),
        delay_ms: None,
    }]);
    ScriptedProvider::new(
        Script::new(
            (0..turns)
                .flat_map(|_| [read.clone(), ScriptedTurn::text("done")])
                .collect(),
        )
        .with_limits(WIDE),
    )
}

fn configure_rules(fixture: &Fixture, revision: u64, disabled: bool, effects: &[&str]) -> Value {
    use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
    let service =
        ConfigService::new(fixture.harness.store().clone()).with_tool_names(vec!["fs.read".into()]);
    let rules: Vec<_> = effects.iter().map(|effect| json!({"source":"operator", "effect":effect, "matcher":"fs.read", "reason":"test"})).collect();
    let root = pet_kernel::paths::display_path(&fixture.root.join("workspace"));
    let patch = if revision == 0 {
        json!({
            "workspace":{"workspaceId":"ws:rules", "canonicalPath":root}, "execTier":"workspace", "approvalMode":"ask",
            "budgets":{"maxRequests":40,"maxInputTokens":400000,"maxOutputTokens":32000,"maxWallClockSeconds":1800},
            "disabledTools": if disabled { vec!["fs.read"] } else { vec![] }, "permissionRules":rules,
        })
    } else {
        json!({"permissionRules": rules})
    };
    let state = if revision == 0 {
        LiveState::idle()
    } else {
        LiveState::turn_running(SESSION)
    };
    let PatchReply::Committed(reply) = service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.into(),
                expected_revision: (revision != 0).then_some(revision),
                patch,
                mutation_id: format!("mutation:rules-{revision}"),
            },
            &state,
        )
        .expect("patch rules")
    else {
        panic!("revision conflict")
    };
    json!([reply.activation.as_str(), reply.revoke_immediate])
}

fn rule_turn_decision(fixture: &Fixture, turn: &str) -> Value {
    fixture
        .events(BRANCH)
        .into_iter()
        .find(|event| {
            event.identity.turn_id.as_deref() == Some(turn)
                && event.category == Category::PermissionDecision
        })
        .expect("permission decision")
        .payload
}

#[tokio::test(flavor = "multi_thread")]
async fn persisted_rules_and_disabled_tools_decide_the_same_real_read() {
    for (label, disabled, effects, expected) in [
        ("disabled", true, vec![], "deny"),
        ("allow", false, vec!["allow"], "allow"),
        ("conflict", true, vec!["allow"], "deny"),
        ("three-effects", false, vec!["allow", "ask", "deny"], "deny"),
        ("ask-allow", false, vec!["allow", "ask"], "deny"),
    ] {
        let fixture = Fixture::with_provider(label, Arc::new(rule_read_script(1)), |config| {
            config.policy.allowed_tools.retain(|name| name != "fs.read");
        });
        std::fs::write(fixture.root.join("workspace/probe.txt"), "synthetic read").unwrap();
        configure_rules(&fixture, 0, disabled, &effects);
        let turn = fixture
            .run_turn(BRANCH, "submission:rules", "read the fixture")
            .await;
        let outcome = rule_turn_decision(&fixture, &turn);
        assert_eq!(outcome["decision"], expected, "{label}: {outcome}");
        assert_eq!(
            outcome["decisionReason"],
            match label {
                "allow" => "config_allow",
                "ask-allow" => "noninteractive_default_deny",
                _ => "hard_guard_deny",
            }
        );
        fixture.cleanup();
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn persisted_rule_narrowing_revokes_an_offered_tool_inside_a_real_turn() {
    let provider = Arc::new(RuleTestProvider {
        scripted: rule_read_script(1),
        first: AtomicBool::new(false),
        entered: tokio::sync::Notify::new(),
        release: tokio::sync::Notify::new(),
    });
    let fixture = Fixture::with_provider("rules-revoke", provider.clone(), |_| {});
    std::fs::write(fixture.root.join("workspace/probe.txt"), "synthetic read").unwrap();
    configure_rules(&fixture, 0, false, &["allow"]);
    let turn = fixture.start_turn(BRANCH, "submission:rules-revoke", "read the fixture");
    tokio::time::timeout(Duration::from_secs(10), provider.entered.notified())
        .await
        .unwrap();
    assert_eq!(
        configure_rules(&fixture, 1, false, &["deny"]),
        json!(["applied", true])
    );
    provider.release.notify_one();
    fixture.wait_idle(BRANCH).await;
    let decision = rule_turn_decision(&fixture, &turn);
    assert_eq!(decision["decisionReason"], "hard_guard_deny");
    assert_eq!(decision["permissionRevision"], 3);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn persisted_rule_widening_waits_for_the_next_real_turn() {
    let provider = Arc::new(RuleTestProvider {
        scripted: rule_read_script(2),
        first: AtomicBool::new(false),
        entered: tokio::sync::Notify::new(),
        release: tokio::sync::Notify::new(),
    });
    let fixture = Fixture::with_provider("rules-midturn", provider.clone(), |_| {});
    std::fs::write(fixture.root.join("workspace/probe.txt"), "synthetic read").unwrap();
    configure_rules(&fixture, 0, false, &["ask"]);
    let turn = fixture.start_turn(BRANCH, "submission:rules-before", "read the fixture");
    tokio::time::timeout(Duration::from_secs(10), provider.entered.notified())
        .await
        .unwrap();
    assert_eq!(
        configure_rules(&fixture, 1, false, &["allow"]),
        json!(["next_turn", false])
    );
    provider.release.notify_one();
    fixture.wait_idle(BRANCH).await;
    assert_eq!(
        rule_turn_decision(&fixture, &turn)["decisionReason"],
        "noninteractive_default_deny"
    );
    let turn = fixture
        .run_turn(BRANCH, "submission:rules-after", "read the fixture again")
        .await;
    assert_eq!(rule_turn_decision(&fixture, &turn)["decision"], "allow");
    fixture.cleanup();
}
