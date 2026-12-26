//! R1a: the canonical branch switch, and the one reader that turns it into history.
//!
//! Taking a message back is not an edit of the log. It is a `branch` record appended to
//! the parent's log, and one reader — [`pet_store::Store::canonical_history`] — that
//! answers "what is this branch's conversation" as *the parent's records through the
//! cut, then the branch's own*. Everything else in this file exists to pin one of the
//! ways that answer could be wrong:
//!
//! * the recalled message (and everything after it on the old branch) must not reach the
//!   new branch's prompt, no matter how the history is folded;
//! * a compaction written *below* a cut is inherited — with its summary bytes and its
//!   pointer — and a compaction written *between* two cuts is inherited by the next fork
//!   as well (recursive fork: the same rule, applied again);
//! * a record written on the old branch **after** the fork (a cancelled turn's terminal, a
//!   straggling result) is audit evidence for that branch and never history for the new
//!   one;
//! * a restart reads the same cut and the same positions, because the positions are a
//!   function of the fork chain and not of what this process happened to read;
//! * an anchor that cannot be re-established — missing, not a user message, or stated
//!   with the wrong cut — is an explicit failure, never a plausible-looking history;
//! * recalling the same message twice is one branch, and two branches claiming one cut
//!   is not a chain.
//!
//! What this file does **not** claim (R1B/R2): no RPC method records a fork yet, the
//! running-turn cancel → quiescent → fork path is not wired, and no real (paid) provider
//! was called. The last test drives the real loop's own `build_context` against a
//! scripted provider, which is the strongest statement available in this batch: the
//! request the loop *would* send carries the prefix plus the edited input.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_context::{ContextBudget, History};
use pet_kernel::canonical::payload_digest;
use pet_kernel::event::{validate_event, Category, CompactionReason, EventEnvelope};
use pet_kernel::ports::{ModelLimits, PermissionMode};
use pet_kernel::{
    AcceptOutcome, CancelToken, DedupKey, Identity, IntentKind, VerifyMode, VerifySpec,
};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::{BranchForkRequest, NewEvent, Store, StoreError, StoreOptions};

const SESSION: &str = "session:recall";

/// The model every assembly below is measured against: big enough that no cut is chosen
/// by accident, so the only cut in a prompt is the one the log states.
const WINDOW: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

// ---------------------------------------------------------------------------
// Fixture
// ---------------------------------------------------------------------------

struct Fixture {
    root: PathBuf,
    store: Store,
}

impl Fixture {
    fn new(label: &str) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-recall-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let store = Store::open(StoreOptions::new(
            &root,
            "profile:test",
            "instance:recall",
            3,
        ))
        .expect("store opens");
        Fixture { root, store }
    }

    /// The store dropped first: on Windows an open handle keeps its files undeletable,
    /// so a cleanup that runs while the store lives leaves a tree behind on every run.
    fn cleanup(self) {
        let Fixture { root, store } = self;
        drop(store);
        let _ = std::fs::remove_dir_all(&root);
    }

    fn identity(&self, branch: &str, turn: &str) -> Identity {
        Identity::new(
            "profile:test",
            "instance:recall",
            3,
            "backend:local-harness",
            SESSION,
            branch,
        )
        .with_turn(turn)
    }

    /// The user's words, in the shape the loop writes them: a real blob behind
    /// `contentRef`, so every reader below gets the text back verbatim.
    fn user_payload(&self, label: &str, text: &str) -> Value {
        let bytes = text.as_bytes().to_vec();
        let blob = self.store.put_blob(&bytes).expect("user blob");
        json!({
            "submissionId": format!("submission:{label}"),
            "acceptanceReceiptRef": format!("receipt:{label}"),
            "intentKind": "user_message",
            "sourceKind": "ui",
            "payloadDigest": payload_digest(&json!({"text": text})).expect("digest"),
            "canonicalizationVersion": "g1-cjson-v1",
            "contentRef": {
                "blobId": format!("blob:{}", blob.digest),
                "digest": blob.digest,
                "totalBytes": blob.total_bytes,
                "preview": text.chars().take(40).collect::<String>(),
                "durability": "fsynced",
                "reachable": true,
            },
        })
    }

    fn answer_payload(&self, label: &str, text: &str) -> Value {
        json!({
            "requestId": format!("request:{label}"),
            "providerId": "test-scripted",
            "modelId": "test-model",
            "finishReason": "stop",
            "blocks": [{"kind": "text", "text": text}],
        })
    }

    /// One complete turn (the user's message, then the answer), durable and published.
    fn seed_turn(&self, branch: &str, label: &str, user: &str, answer: &str) -> Vec<EventEnvelope> {
        let identity = self.identity(branch, &format!("turn:{label}"));
        let written = self
            .store
            .append_events(vec![
                NewEvent::new(
                    format!("event:{label}-user"),
                    Category::UserIntent,
                    &identity,
                    self.user_payload(label, user),
                ),
                NewEvent::new(
                    format!("event:{label}-answer"),
                    Category::ModelMessage,
                    &identity,
                    self.answer_payload(label, answer),
                ),
            ])
            .expect("seed turn");
        let last = written
            .iter()
            .map(|event| event.sequence)
            .max()
            .unwrap_or(0);
        self.store
            .publish_through(SESSION, branch, last)
            .expect("publish the turn");
        written
    }

    /// The durable cut, written the way the loop writes it: the summary document first
    /// (one writer, [`pet_context::summary_document`]), then the record that points at it.
    ///
    /// `from`/`to` are **lineage positions**, which is the coordinate space a compaction
    /// record states: the assembly that chose the cut saw the projection, so the range it
    /// records is in that same space (see `pet_store::branch`'s module docs).
    fn compaction(
        &self,
        branch: &str,
        label: &str,
        event_id: &str,
        from: u64,
        to: u64,
        summary: &str,
    ) -> EventEnvelope {
        let plan = pet_context::CompactionPlan {
            cut_sequence: to,
            keep_from_sequence: to + 1,
            summary_text: summary.to_string(),
            from_sequence: from,
            to_sequence: to,
            splits_tool_pair: false,
            reason: CompactionReason::Budget,
            context_revision: 1,
            previous_epoch: Some("epoch-before".to_string()),
            persisted: true,
            unread_events: 0,
            folded_events: to - from + 1,
            folded_tokens: 400,
            summary_tokens: 40,
            sections: None,
            tool_rounds_since_previous_cut: 0,
            summary_source: pet_context::SummarySource::Mechanical,
            summary_fallback: None,
        };
        let document = pet_context::summary_document(&plan);
        let blob = self.store.put_blob(&document).expect("summary blob");
        let identity = self.identity(branch, &format!("turn:{label}"));
        let written = self
            .store
            .append_events(vec![NewEvent::new(
                event_id,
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
                    "eventRange": {"fromSequence": from, "toSequence": to},
                    "losslessPointer": {
                        "eventRangeStart": from,
                        "eventRangeEnd": to,
                    },
                    "splitsToolPair": false,
                }),
            )])
            .expect("compaction record");
        let last = written[0].sequence;
        self.store
            .publish_through(SESSION, branch, last)
            .expect("publish the cut");
        written[0].clone()
    }

    /// A person taking one message back: the one call the product will make.
    fn recall(
        &self,
        parent: &str,
        child: &str,
        label: &str,
        anchor_event_id: &str,
        event_id: &str,
    ) -> Result<pet_store::BranchFork, StoreError> {
        let turn = format!("turn:{label}");
        self.store.record_branch_fork(BranchForkRequest::recall(
            &self.identity(parent, &turn),
            event_id,
            child,
            &turn,
            anchor_event_id,
        ))
    }

    fn history(&self, branch: &str) -> pet_store::CanonicalHistory {
        self.windowed(branch, 4_000)
    }

    fn windowed(&self, branch: &str, window: u32) -> pet_store::CanonicalHistory {
        self.store
            .canonical_history(SESSION, branch, window)
            .expect("canonical history")
    }

    fn events_of(&self, branch: &str) -> Vec<EventEnvelope> {
        self.store
            .read_all_events(SESSION, branch)
            .expect("read events")
    }

    /// The messages one turn on `branch` would send, assembled by the product's own
    /// assembler out of the canonical history — no hand-splicing anywhere.
    fn messages(&self, branch: &str) -> Vec<(String, String)> {
        self.messages_within(branch, 4_000)
    }

    fn messages_within(&self, branch: &str, window: u32) -> Vec<(String, String)> {
        let history = self.windowed(branch, window);
        let blobs = StoreBlobs(&self.store);
        let state = pet_context::assemble(
            "you are a test assistant",
            History {
                seed: None,
                events: &history.events,
                earlier_compaction: history.earlier_compaction.as_ref(),
                truncated_before: history.truncated_before,
            },
            None,
            &ContextBudget::for_model(WINDOW, None),
            &blobs,
            0,
        );
        state
            .messages()
            .into_iter()
            // The system prompt is not history: it is the same on every branch and says
            // nothing about what a recall did.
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
}

/// The store's blobs, read through the same trait `pet_context` reads summaries with.
struct StoreBlobs<'a>(&'a Store);

impl pet_context::BlobReader for StoreBlobs<'_> {
    fn read_blob(&self, digest: &str) -> Option<Vec<u8>> {
        self.0.get_blob(digest).ok()
    }
}

fn branch_records(fixture: &Fixture, branch: &str) -> Vec<EventEnvelope> {
    fixture
        .events_of(branch)
        .into_iter()
        .filter(|event| event.category == Category::Branch)
        .collect()
}

fn reason_of(error: &StoreError) -> &'static str {
    match error {
        StoreError::BranchUnrecoverable { reason, .. } => reason,
        other => panic!("expected a branch failure, got {other}"),
    }
}

#[test]
fn a_cut_below_the_parent_retention_floor_is_fail_closed() {
    let fixture = Fixture::new("retained-cut");
    fixture.seed_turn("branch:b1", "t1", "old anchor", "old answer");
    fixture.seed_turn("branch:b1", "t2", "new anchor", "new answer");
    let root = fixture.root.clone();
    // Taken before the store moves: the identity is the fixture's, not the store's, and the
    // reopen below is the point of this test.
    let anchor_identity = fixture.identity("branch:b1", "turn:t1");
    drop(fixture.store);
    let policy = pet_store::RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1000);
    let mut options = pet_store::StoreOptions::new(&root, "profile:test", "instance:recall", 3);
    options.retention = Some(policy);
    let store = Store::open(options).expect("open with small retention");
    store.prune().expect("prune the old anchor");
    let error = store
        .record_branch_fork(pet_store::branch::BranchForkRequest::recall(
            &anchor_identity,
            "event:retained-fork",
            "branch:b2",
            "turn:t1",
            "event:t1-user",
        ))
        .expect_err("a pruned anchor is not recoverable");
    assert_eq!(reason_of(&error), "anchor_missing");
    assert!(store.branch_fork(SESSION, "branch:b2").unwrap().is_none());
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// The rule: parent through the cut, then this branch
// ---------------------------------------------------------------------------

#[test]
fn a_fork_cannot_commit_after_its_anchor_has_been_cleared() {
    let fixture = Fixture::new("cleared-anchor");
    fixture.seed_turn("branch:b1", "t1", "first request", "first reply");
    fixture.seed_turn("branch:b1", "t2", "taken back", "second reply");
    let identity = fixture.identity("branch:b1", "turn:t2");
    fixture
        .store
        .invalidate_history_memory(&identity, "clear")
        .expect("clear commits");
    let error = fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "t2",
            "event:t2-user",
            "event:clear-fork",
        )
        .expect_err("a cleared anchor must not produce a fork");
    assert_eq!(reason_of(&error), "anchor_not_visible");
    assert!(fixture
        .store
        .branch_fork(SESSION, "branch:b2")
        .unwrap()
        .is_none());
    fixture.cleanup();
}

#[test]
fn a_forked_branch_reads_the_parents_history_through_the_cut_and_its_own_after_it() {
    let fixture = Fixture::new("through-the-cut");
    // b1: turn one, a durable cut over it, turn two — then turn two is taken back.
    fixture.seed_turn(
        "branch:b1",
        "t1",
        "第一句：帮我看看这个文件",
        "我读了一下，有两个问题",
    );
    fixture.compaction("branch:b1", "t1", "event:cut1", 1, 2, "封存：第一轮问答");
    fixture.seed_turn(
        "branch:b1",
        "t2",
        "第二句：打错字了",
        "我在回答一句打错字的话",
    );
    let b1 = fixture.events_of("branch:b1");
    // Sequences 1..5 in the parent: user, answer, cut, user, answer.
    assert_eq!(
        b1.iter().map(|event| event.sequence).collect::<Vec<_>>(),
        vec![1, 2, 3, 4, 5]
    );
    let anchor = b1
        .iter()
        .find(|event| event.event_id == "event:t2-user")
        .expect("the recalled message")
        .clone();
    assert_eq!(anchor.sequence, 4);

    let fork = fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "t2",
            &anchor.event_id,
            "event:fork1",
        )
        .expect("the fork is recorded");
    assert_eq!(fork.parent_branch_id, "branch:b1");
    assert_eq!(fork.forked_at_sequence, 3);
    assert_eq!(fork.anchor_sequence, 4);
    assert_eq!(fork.from_turn_id, "turn:t2");
    assert_eq!(fork.reason, "undo");
    assert_eq!(fork.actor, "user");
    assert!(
        !fork.declared_at.is_empty(),
        "the record states its own time"
    );

    // The new branch's first turn is the edited message.
    fixture.seed_turn("branch:b2", "t3", "第二句：改好了", "这次看明白了");

    let history = fixture.history("branch:b2");
    // Inherited b1 through the cut (sequences 1..3), then b2's own (1..2), numbered by
    // lineage position so a single flat log can express a fork chain.
    assert_eq!(
        history
            .events
            .iter()
            .map(|event| (event.event_id.clone(), event.sequence))
            .collect::<Vec<_>>(),
        vec![
            ("event:t1-user".to_string(), 1),
            ("event:t1-answer".to_string(), 2),
            ("event:cut1".to_string(), 3),
            ("event:t3-user".to_string(), 4),
            ("event:t3-answer".to_string(), 5),
        ]
    );
    // The recalled message and the answer it produced stay on the old branch: they are
    // after the cut, so nothing inherits them.
    assert!(
        !history
            .events
            .iter()
            .any(|event| event.event_id == "event:t2-user" || event.event_id == "event:t2-answer"),
        "the taken-back turn must not be inherited"
    );
    assert!(!history.truncated_before);
    assert_eq!(history.segments.len(), 2);
    assert_eq!(history.segments[0].branch_id, "branch:b1");
    assert_eq!(history.segments[0].inherited_through, Some(3));
    assert_eq!(history.segments[1].branch_id, "branch:b2");
    assert_eq!(history.segments[1].inherited_through, None);
    assert_eq!(history.forks.len(), 1);

    // The prompt is the prefix (folded by the inherited cut) plus the edited input. The
    // summary record itself is a cut, not a message — its *text* is what the model sees.
    let messages = fixture.messages("branch:b2");
    assert_eq!(
        messages.len(),
        3,
        "summary, then the new turn: {messages:?}"
    );
    assert_eq!(messages[0].0, "user");
    assert!(messages[0].1.contains("封存：第一轮问答"), "{messages:?}");
    assert_eq!(
        messages[1],
        ("user".to_string(), "第二句：改好了".to_string())
    );
    assert_eq!(
        messages[2],
        ("assistant".to_string(), "这次看明白了".to_string())
    );
    let wire = messages
        .iter()
        .map(|(_, text)| text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        !wire.contains("打错字"),
        "the recalled words reached the prompt: {wire}"
    );
    assert!(!wire.contains("我在回答一句打错字的话"), "{wire}");
    fixture.cleanup();
}

#[test]
fn the_old_branch_keeps_every_record_it_had_and_the_declaration_out_of_the_new_history() {
    let fixture = Fixture::new("old-branch-audit");
    fixture.seed_turn("branch:b1", "t1", "keep me", "kept");
    fixture.seed_turn("branch:b1", "t2", "take this back", "an answer to it");
    fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "t2",
            "event:t2-user",
            "event:fork1",
        )
        .expect("fork recorded");
    fixture.seed_turn("branch:b2", "t3", "edited", "answered");

    // Nothing was deleted: the parent still holds all four records plus the declaration.
    let parent = fixture.events_of("branch:b1");
    assert_eq!(
        parent
            .iter()
            .map(|event| event.event_id.as_str())
            .collect::<Vec<_>>(),
        vec![
            "event:t1-user",
            "event:t1-answer",
            "event:t2-user",
            "event:t2-answer",
            "event:fork1",
        ]
    );
    // The declaration is written after the cut, which is why the child does not inherit
    // it: the whole "read the parent through the cut" rule needs no special case.
    let declaration = parent.last().expect("declaration");
    assert_eq!(declaration.category, Category::Branch);
    assert_eq!(declaration.sequence, 5);
    assert!(
        declaration.sequence > 3,
        "the declaration must sit above the cut it states"
    );

    // The old branch's own history is complete and still readable as one conversation.
    let old = fixture.messages("branch:b1");
    assert_eq!(
        old,
        vec![
            ("user".to_string(), "keep me".to_string()),
            ("assistant".to_string(), "kept".to_string()),
            ("user".to_string(), "take this back".to_string()),
            ("assistant".to_string(), "an answer to it".to_string()),
        ]
    );
    // ... and the new branch's history does not contain the declaration either.
    let new = fixture.history("branch:b2");
    assert!(
        !new.events
            .iter()
            .any(|event| event.category == Category::Branch),
        "a fork declaration is not a message and must not enter the child's history"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Recursive fork: the same rule, applied again
// ---------------------------------------------------------------------------

#[test]
fn a_recursive_fork_inherits_each_cut_and_a_compaction_written_between_them() {
    let fixture = Fixture::new("recursive");
    // b1: three turns.
    fixture.seed_turn("branch:b1", "a1", "b1 第一句", "b1 答一");
    fixture.seed_turn("branch:b1", "a2", "b1 第二句", "b1 答二");
    fixture.seed_turn("branch:b1", "a3", "b1 第三句", "b1 答三");
    // Take b1's second turn back → b2 inherits b1 sequences 1..2.
    fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "a2",
            "event:a2-user",
            "event:fork1",
        )
        .expect("first fork");
    // b2 continues: a replacement second turn, then a durable cut over *everything it
    // has* — which includes the inherited prefix, so the range is stated in lineage
    // positions (b1's 1..2 are positions 1..2, b2's own 1..2 are 3..4).
    fixture.seed_turn("branch:b2", "b2", "b2 改写过的第二句", "b2 答二");
    fixture.compaction(
        "branch:b2",
        "b2",
        "event:cut-b2",
        1,
        4,
        "封存：b1 的继承段 + b2 的改写段",
    );
    fixture.seed_turn("branch:b2", "b3", "b2 第三句", "b2 答三");
    // Now take b2's third turn back → b3 inherits b2 through its own cut (b2 sequence 3).
    fixture
        .recall(
            "branch:b2",
            "branch:b3",
            "b3",
            "event:b3-user",
            "event:fork2",
        )
        .expect("second fork");
    fixture.seed_turn("branch:b3", "c3", "b3 再改一次", "b3 答三");

    let history = fixture.history("branch:b3");
    assert_eq!(
        history
            .events
            .iter()
            .map(|event| (event.event_id.clone(), event.sequence))
            .collect::<Vec<_>>(),
        vec![
            ("event:a1-user".to_string(), 1),
            ("event:a1-answer".to_string(), 2),
            ("event:b2-user".to_string(), 3),
            ("event:b2-answer".to_string(), 4),
            ("event:cut-b2".to_string(), 5),
            ("event:c3-user".to_string(), 6),
            ("event:c3-answer".to_string(), 7),
        ],
        "positions are a function of the fork chain: b1 1..2, b2 1..3, b3 1..2"
    );
    // b2's third turn (the one taken back by the second fork) is above b2's cut and does
    // not enter b3; b1's records above the first cut never entered b2 either.
    for absent in [
        "event:a2-user",
        "event:a2-answer",
        "event:b3-user",
        "event:b3-answer",
    ] {
        assert!(
            !history.events.iter().any(|event| event.event_id == absent),
            "{absent} must stay on its own branch"
        );
    }
    assert_eq!(history.forks.len(), 2);
    assert_eq!(
        history
            .forks
            .iter()
            .map(|fork| (fork.branch_id.as_str(), fork.parent_branch_id.as_str()))
            .collect::<Vec<_>>(),
        vec![("branch:b2", "branch:b1"), ("branch:b3", "branch:b2")]
    );

    // The compaction written inside b2 is inherited by b3 and still folds exactly what it
    // stated: everything through position 4. The inherited prefix is not re-sent and the
    // third branch's own new message is.
    let messages = fixture.messages("branch:b3");
    assert_eq!(messages.len(), 3, "{messages:?}");
    assert!(
        messages[0].1.contains("封存：b1 的继承段 + b2 的改写段"),
        "{messages:?}"
    );
    assert_eq!(messages[1], ("user".to_string(), "b3 再改一次".to_string()));
    assert_eq!(
        messages[2],
        ("assistant".to_string(), "b3 答三".to_string())
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Late records on the old branch
// ---------------------------------------------------------------------------

#[test]
fn a_late_record_on_the_old_branch_never_reaches_the_new_one() {
    let fixture = Fixture::new("late");
    fixture.seed_turn("branch:b1", "t1", "第一句", "答一");
    fixture.seed_turn("branch:b1", "t2", "要撤回的一句", "答二");
    fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "t2",
            "event:t2-user",
            "event:fork1",
        )
        .expect("fork recorded");
    fixture.seed_turn("branch:b2", "t3", "改好了的一句", "答三");
    let before = fixture.history("branch:b2");
    let messages_before = fixture.messages("branch:b2");

    // The cancelled turn's own tail arrives *after* the switch, on the branch it belongs
    // to: a terminal and one more model block. This is the straggler the design calls a
    // "late old event".
    let late_identity = fixture.identity("branch:b1", "turn:t2");
    let late = fixture
        .store
        .append_events(vec![
            NewEvent::new(
                "event:t2-late-answer",
                Category::ModelMessage,
                &late_identity,
                fixture.answer_payload("t2-late", "迟到的一句：不该进入新分支"),
            ),
            NewEvent::new(
                "event:t2-terminal",
                Category::TurnTerminal,
                &late_identity,
                json!({
                    "turnId": "turn:t2",
                    "terminalState": "cancelled",
                    "reasonCodes": [{"code": "user_cancelled", "detail": "the user took the message back"}],
                    "finalizationAttempts": 0,
                    "quiescence": {
                        "cancelRequested": true,
                        "logicalResultSettled": true,
                        "executionQuiescent": true,
                        "sideEffectUnknown": false,
                    },
                }),
            ),
        ])
        .expect("late records are appendable");
    let last = late.iter().map(|event| event.sequence).max().unwrap_or(0);
    fixture
        .store
        .publish_through(SESSION, "branch:b1", last)
        .expect("publish the late records");

    // The new branch is untouched, record for record.
    let after = fixture.history("branch:b2");
    assert_eq!(
        before
            .events
            .iter()
            .map(|event| (event.event_id.clone(), event.sequence))
            .collect::<Vec<_>>(),
        after
            .events
            .iter()
            .map(|event| (event.event_id.clone(), event.sequence))
            .collect::<Vec<_>>()
    );
    assert_eq!(fixture.messages("branch:b2"), messages_before);
    // ... while the old branch audits them, because that is where they happened.
    let old = fixture.events_of("branch:b1");
    assert!(old
        .iter()
        .any(|event| event.event_id == "event:t2-late-answer"));
    assert!(old
        .iter()
        .any(|event| event.event_id == "event:t2-terminal"));
    fixture.cleanup();
}

#[test]
fn a_window_that_cuts_the_head_still_carries_the_inherited_cut_as_a_fact() {
    let fixture = Fixture::new("window");
    fixture.seed_turn("branch:b1", "t1", "很久以前的请求", "很久以前的回答");
    fixture.compaction("branch:b1", "t1", "event:cut1", 1, 2, "封存：很久以前");
    fixture.seed_turn("branch:b1", "t2", "要撤回的一句", "答二");
    fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "t2",
            "event:t2-user",
            "event:fork1",
        )
        .expect("fork recorded");
    fixture.seed_turn("branch:b2", "t3", "改好了的一句", "答三");

    // A window small enough that the inherited prefix does not fit: the read is bounded
    // (that is what the window is for), but the *cut* behind it must not disappear with
    // the records, and the branch's own newest records must be the ones kept.
    let windowed = fixture.windowed("branch:b2", 2);
    assert!(windowed.truncated_before);
    assert_eq!(
        windowed
            .events
            .iter()
            .map(|event| (event.event_id.clone(), event.sequence))
            .collect::<Vec<_>>(),
        vec![
            ("event:t3-user".to_string(), 4),
            ("event:t3-answer".to_string(), 5),
        ]
    );
    let earlier = windowed
        .earlier_compaction
        .as_ref()
        .expect("the cut below the window is still a fact the prompt rests on");
    assert_eq!(earlier.event_id, "event:cut1");
    assert_eq!(earlier.sequence, 3, "stated at its lineage position");

    let messages = fixture.messages_within("branch:b2", 2);
    assert_eq!(messages.len(), 3, "{messages:?}");
    assert!(messages[0].1.contains("封存：很久以前"), "{messages:?}");
    assert_eq!(
        messages[1],
        ("user".to_string(), "改好了的一句".to_string())
    );

    // The same read with no window is the whole lineage, and it is not truncated.
    let whole = fixture.windowed("branch:b2", 0);
    assert!(!whole.truncated_before);
    assert_eq!(whole.events.len(), 5);
    assert!(whole.earlier_compaction.is_none());
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Restart
// ---------------------------------------------------------------------------

#[test]
fn a_restart_reads_the_same_branch_the_same_cut_and_the_same_positions() {
    let fixture = Fixture::new("restart");
    fixture.seed_turn("branch:b1", "t1", "重启前第一句", "答一");
    fixture.compaction("branch:b1", "t1", "event:cut1", 1, 2, "封存：重启前");
    fixture.seed_turn("branch:b1", "t2", "要撤回的一句", "答二");
    fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "t2",
            "event:t2-user",
            "event:fork1",
        )
        .expect("fork recorded");
    fixture.seed_turn("branch:b2", "t3", "改好了的一句", "答三");
    let before = fixture.history("branch:b2");
    let messages_before = fixture.messages("branch:b2");
    let root = fixture.root.clone();
    // The process that recorded the fork is gone: store closed, lease released, no
    // in-memory fork chain and no remembered cut.
    drop(fixture);
    // A fresh process: no in-memory fork chain, no remembered cut.
    let reopened = Store::open(StoreOptions::new(
        &root,
        "profile:test",
        "instance:recall",
        9,
    ))
    .expect("store reopens");
    let fixture = Fixture {
        root,
        store: reopened,
    };
    let after = fixture.history("branch:b2");
    assert_eq!(before.forks, after.forks);
    assert_eq!(before.segments, after.segments);
    assert_eq!(
        before
            .events
            .iter()
            .map(|event| (event.event_id.clone(), event.sequence))
            .collect::<Vec<_>>(),
        after
            .events
            .iter()
            .map(|event| (event.event_id.clone(), event.sequence))
            .collect::<Vec<_>>()
    );
    assert_eq!(fixture.messages("branch:b2"), messages_before);
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Anchors that cannot be re-established
// ---------------------------------------------------------------------------

#[test]
fn a_fork_whose_anchor_is_gone_is_refused_before_anything_is_written() {
    let fixture = Fixture::new("anchor-gone");
    fixture.seed_turn("branch:b1", "t1", "第一句", "答一");
    let error = fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "t2",
            "event:does-not-exist",
            "event:fork1",
        )
        .expect_err("an anchor that is not in the log cannot anchor a fork");
    assert_eq!(reason_of(&error), "anchor_missing");
    assert!(branch_records(&fixture, "branch:b1").is_empty());

    // The branch's very first record cannot be taken back: there is nothing before it.
    let error = fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "t1",
            "event:t1-user",
            "event:fork2",
        )
        .expect_err("a fork before the branch's first record has no anchor");
    assert_eq!(reason_of(&error), "anchor_absent");
    assert!(branch_records(&fixture, "branch:b1").is_empty());

    // An answer is not the user's message, whatever the cut arithmetic says.
    let error = fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "t1",
            "event:t1-answer",
            "event:fork3",
        )
        .expect_err("a cut in front of an answer is not 'the message was taken back'");
    assert_eq!(reason_of(&error), "anchor_not_a_user_message");
    assert!(branch_records(&fixture, "branch:b1").is_empty());
    fixture.cleanup();
}

#[test]
fn a_stored_fork_whose_anchor_moved_is_reported_not_guessed() {
    let fixture = Fixture::new("anchor-moved");
    fixture.seed_turn("branch:b1", "t1", "第一句", "答一");
    fixture.seed_turn("branch:b1", "t2", "第二句", "答二");

    // A record written outside `record_branch_fork` — the shape a bug or an older build
    // could leave behind. The kernel's own gate still accepts the record: it states a cut
    // and an anchor, they are just not the same pair the log holds.
    let payload = |anchor_sequence: u64, cut: u64, branch: &str| {
        json!({
            "branchId": branch,
            "parentBranchId": "branch:b1",
            "forkedAtSequence": cut,
            "reason": "undo",
            "fromTurnId": "turn:t2",
            "anchorEventId": "event:t2-user",
            "anchorSequence": anchor_sequence,
            "actor": "user",
        })
    };
    let identity = fixture.identity("branch:b1", "turn:t2");
    let written = fixture
        .store
        .append_events(vec![
            NewEvent::new(
                "event:fork-moved",
                Category::Branch,
                &identity,
                // The anchor is really at sequence 3; the record claims 4 and cut 3.
                payload(4, 3, "branch:b2"),
            ),
            NewEvent::new(
                "event:fork-wrong-kind",
                Category::Branch,
                &identity,
                json!({
                    "branchId": "branch:b3",
                    "parentBranchId": "branch:b1",
                    "forkedAtSequence": 2,
                    "reason": "undo",
                    "fromTurnId": "turn:t1",
                    "anchorEventId": "event:t1-answer",
                    "anchorSequence": 3,
                    "actor": "user",
                }),
            ),
        ])
        .expect("the records are schema-valid");
    for event in &written {
        validate_event(event).expect("kernel gate accepts the shape");
    }
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    fixture
        .store
        .publish_through(SESSION, "branch:b1", last)
        .expect("publish the records");

    let error = fixture
        .store
        .canonical_history(SESSION, "branch:b2", 4_000)
        .expect_err("a cut that is not one record in front of its anchor cannot be rebuilt");
    assert_eq!(reason_of(&error), "cut_mismatch");
    assert!(error.to_string().contains("event:t2-user"), "{error}");

    let error = fixture
        .store
        .canonical_history(SESSION, "branch:b3", 4_000)
        .expect_err("a fork anchored at an answer is not a fork");
    assert_eq!(reason_of(&error), "anchor_not_a_user_message");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Serial recall: idempotent, one head per cut
// ---------------------------------------------------------------------------

#[test]
fn recalling_the_same_message_twice_is_one_branch_and_two_heads_at_one_cut_is_refused() {
    let fixture = Fixture::new("idempotent");
    fixture.seed_turn("branch:b1", "t1", "第一句", "答一");
    fixture.seed_turn("branch:b1", "t2", "重复点击的一句", "答二");

    let first = fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "t2",
            "event:t2-user",
            "event:fork1",
        )
        .expect("first click");
    // The same click again, even with a fresh record id: one branch, one declaration.
    let second = fixture
        .recall(
            "branch:b1",
            "branch:b2",
            "t2",
            "event:t2-user",
            "event:fork1-again",
        )
        .expect("a repeated recall is answered, not duplicated");
    assert_eq!(first, second);
    assert_eq!(branch_records(&fixture, "branch:b1").len(), 1);

    // A second branch from the same (parent, cut) is not a chain: one cut has one head.
    let error = fixture
        .recall(
            "branch:b1",
            "branch:b9",
            "t2",
            "event:t2-user",
            "event:fork-competing",
        )
        .expect_err("two competing heads from one cut is refused");
    assert_eq!(reason_of(&error), "competing_head");
    assert_eq!(branch_records(&fixture, "branch:b1").len(), 1);

    // A serial second recall moves the head instead: it forks the newest branch.
    fixture.seed_turn("branch:b2", "t3", "改好的一句", "答三");
    let fork = fixture
        .recall(
            "branch:b2",
            "branch:b3",
            "t3",
            "event:t3-user",
            "event:fork2",
        )
        .expect("the next recall forks the branch the user is on");
    assert_eq!(fork.parent_branch_id, "branch:b2");
    let history = fixture.history("branch:b3");
    assert_eq!(history.forks.len(), 2);
    assert!(!history
        .events
        .iter()
        .any(|event| event.event_id == "event:t3-user"));
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// The request the loop would send
// ---------------------------------------------------------------------------

#[test]
fn the_request_the_loop_sends_after_a_recall_carries_the_prefix_and_the_edited_input() {
    let fixture = Fixture::new("loop-request");
    let workspace = fixture.root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let provider = Arc::new(ScriptedProvider::new(
        Script::new(vec![
            ScriptedTurn::text("答一"),
            ScriptedTurn::text("答二"),
            ScriptedTurn::text("答三"),
        ])
        .with_limits(WINDOW),
    ));

    // Turn one and turn two run on b1, through the real loop and the real store.
    run_turn(
        &fixture,
        &provider,
        &workspace,
        "branch:b1",
        "submission:one",
        "第一句：正事",
    );
    run_turn(
        &fixture,
        &provider,
        &workspace,
        "branch:b1",
        "submission:two",
        "第二句：打错字了",
    );
    let anchor = fixture
        .events_of("branch:b1")
        .into_iter()
        .find(|event| event.category == Category::UserIntent && event.sequence > 2)
        .expect("the second turn's message");
    fixture
        .store
        .record_branch_fork(BranchForkRequest::recall(
            &fixture.identity("branch:b1", "turn:submission-two"),
            "event:fork1",
            "branch:b2",
            "turn:submission-two",
            &anchor.event_id,
        ))
        .expect("the fork is recorded");

    // The next turn runs on the new branch, and the loop's own context builder is what
    // decides what it carries.
    run_turn(
        &fixture,
        &provider,
        &workspace,
        "branch:b2",
        "submission:three",
        "第二句：改好了",
    );
    let request = provider.last_request().expect("the third request");
    let sent = request
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>();
    assert!(
        sent.iter().any(|text| text.contains("第一句：正事")),
        "the prefix before the anchor must still be sent: {sent:?}"
    );
    assert!(
        sent.iter().any(|text| text.contains("第二句：改好了")),
        "the edited message must be the live request: {sent:?}"
    );
    assert!(
        !sent.iter().any(|text| text.contains("第二句：打错字了")),
        "the taken-back message reached the model: {sent:?}"
    );
    assert!(
        !sent.iter().any(|text| text.contains("答二")),
        "the answer to the taken-back message reached the model: {sent:?}"
    );
    fixture.cleanup();
}

fn passing_spec(workspace: &Path) -> VerifySpec {
    let argv: Vec<String> = if cfg!(windows) {
        ["cmd", "/c", "exit 0"]
    } else {
        ["sh", "-c", "exit 0"]
    }
    .iter()
    .map(|part| part.to_string())
    .collect();
    VerifySpec {
        mode: VerifyMode::Command,
        command: argv,
        cwd: workspace.to_path_buf(),
        expect_exit_code: 0,
        expect_file: None,
        expect_digest: None,
        artifacts: Vec::new(),
    }
}

fn run_turn(
    fixture: &Fixture,
    provider: &Arc<ScriptedProvider>,
    workspace: &Path,
    branch: &str,
    submission: &str,
    text: &str,
) {
    let turn_id = format!("turn:{}", submission.replace(':', "-"));
    let identity = fixture.identity(branch, &turn_id);
    let payload = json!({
        "text": text,
        "verification": {"command": ["true"], "cwd": pet_kernel::paths::display_path(workspace), "expectExitCode": 0},
    });
    let dedup = DedupKey::from_identity(&identity, submission);
    let receipt = match fixture
        .store
        .accept_submission(
            &dedup,
            &payload,
            &format!("receipt:{}", submission.replace(':', "-")),
            None,
        )
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity,
        submission_id: submission.to_string(),
        receipt,
        payload_digest: payload_digest(&payload).expect("digest"),
        intent_kind: IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: text.to_string(),
        verification: Some(passing_spec(workspace)),
        attachments: Vec::new(),
    };
    let config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..LoopConfig::default()
    };
    let runner = TurnRunner::new(
        fixture.store.clone(),
        provider.clone(),
        pet_tools::registry(workspace),
        PolicyConfig::for_workspace(&pet_kernel::paths::display_path(workspace), 1).journal_root(
            &pet_kernel::paths::display_path(&fixture.root.join("store")),
        ),
        Arc::new(ProcessVerifier::new()),
        config,
    );
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("runtime");
    runtime
        .block_on(runner.run_turn(request, control))
        .expect("the turn runs");
}
