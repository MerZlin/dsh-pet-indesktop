//! What admitting a steering correction costs is the correction, not the conversation.
//!
//! Admitting one correction used to be answered by decoding the branch's **whole** log and by
//! re-reading every steering blob the turn had ever written. Both costs are per round and both
//! grow for the life of the conversation, so a long turn paid them again on every correction.
//!
//! The property is measured as a **marginal cost**: the same seeded conversation is run twice,
//! once with nothing to admit and once with one correction to admit, and the difference in
//! decoded rows and blob reads is the cost of admitting. That difference must not grow with
//! the history — the tests measure it at two history sizes — while the old code's cost was
//! proportional to the log (≈ one whole-log decode plus one blob per historical correction).
//!
//! `full_log_rows` counts whole-branch `read_all_events` decodes; `blob_reads` counts
//! `get_blob` calls. A duration says "slow here"; these numbers say what the read touched.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use serde_json::json;

use pet_kernel::canonical::payload_digest;
use pet_kernel::event::Category;
use pet_kernel::ports::{
    AcceptanceReceipt, BoxFut, CapabilityState, FinishReason, ModelCapabilities, ModelLimits,
    PermissionMode, Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    SteeringInput, SteeringReceipt, SteeringStatus, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{NewEvent, ReadCounts, Store, StoreOptions};

const STEERING_BLOB_BYTES: usize = 4 * 1024;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-steering-flush-cost-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root,
        "profile:steer-cost",
        "instance:a",
        1,
    ))
    .expect("store opens")
}

fn identity(branch: &str) -> Identity {
    Identity::new(
        "profile:steer-cost",
        "instance:a",
        1,
        "backend:local-harness",
        "session:steer-cost",
        branch,
    )
}

fn accept(
    store: &Store,
    identity: &Identity,
    submission_id: &str,
    text: &str,
    receipt_id: &str,
) -> AcceptanceReceipt {
    let payload = json!({ "text": text });
    let dedup = DedupKey::from_identity(identity, submission_id);
    match store
        .accept_submission(&dedup, &payload, receipt_id, None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("unexpected conflict"),
    }
}

/// A branch that has already lived through `old_turns` turns and has taken `corrections`
/// steering corrections during the current one.
///
/// The rows are durable but unpublished: that is the state `read_all_events` exists for, and
/// it keeps this fixture about the flush instead of about the prompt assembler (which reads
/// published history and would otherwise read every seeded blob itself).
fn seed_history(store: &Store, turn: &Identity, old_events: usize, corrections: usize) {
    let mut events = Vec::with_capacity(old_events + corrections);
    for index in 0..old_events {
        let old_turn_id = format!("turn:old-{}", index % 12);
        let old_turn = turn.clone().with_turn(&old_turn_id);
        events.push(NewEvent::new(
            format!("event:old-{index}"),
            Category::Branch,
            &old_turn,
            json!({
                "kind": "async_consumed",
                "requestId": format!("request:noise-{index}"),
                "receipt": format!("noise:{index}"),
            }),
        ));
    }
    for index in 0..corrections {
        let body = format!("correction {index} {}", "z".repeat(STEERING_BLOB_BYTES));
        let content = store.put_blob(body.as_bytes()).expect("blob");
        events.push(NewEvent::new(
            format!("event:turn-steering-{index}"),
            Category::UserIntent,
            turn,
            json!({
                "submissionId": format!("submission:turn-correction-{index}"),
                "acceptanceReceiptRef": format!("receipt:turn-correction-{index}"),
                "intentKind": "steering",
                "sourceKind": "ui",
                "payloadDigest": payload_digest(&json!({ "text": body })).expect("digest"),
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": {
                    "blobId": format!("blob:{}", content.digest),
                    "digest": content.digest,
                    "totalBytes": content.total_bytes,
                    "durability": "fsynced",
                    "reachable": true,
                },
            }),
        ));
    }
    store.append_events(events).expect("the history is written");
}

struct Scripted {
    limits: ModelLimits,
    turns: Mutex<std::collections::VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
}

impl Scripted {
    fn new(turns: Vec<ProviderOutcome>) -> Arc<Scripted> {
        Arc::new(Scripted {
            limits: ModelLimits::declared(131_072, 4_096).expect("limits"),
            turns: Mutex::new(turns.into()),
            requests: Mutex::new(Vec::new()),
        })
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        "provider:steer-cost"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.limits,
            CapabilityState::Supported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests
            .lock()
            .expect("requests")
            .push(request.clone());
        Box::pin(async move {
            // A long history can make the assembler ask for a semantic summary; that is the
            // context layer's own request, not the round this test is counting.
            if request
                .messages
                .iter()
                .any(|message| message.text.contains("You are compacting earlier turns"))
            {
                sink.on_text(r#"{"unfinished":[]}"#);
                sink.on_usage(Usage::reported(10, 5));
                return Ok(ProviderOutcome {
                    finish_reason: FinishReason::Stop,
                    usage: Usage::reported(10, 5),
                    text: r#"{"unfinished":[]}"#.to_string(),
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                });
            }
            let outcome = self
                .turns
                .lock()
                .expect("script")
                .pop_front()
                .unwrap_or_else(|| text("done"));
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

fn text(answer: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(10, 5),
        text: answer.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

fn steering_input(
    submission_id: &str,
    receipt: AcceptanceReceipt,
    text: &str,
    target_turn: Option<&str>,
) -> SteeringInput {
    SteeringInput {
        submission_id: submission_id.to_string(),
        steering_receipt: SteeringReceipt {
            submission_id: submission_id.to_string(),
            accepted_at: receipt.accepted_at.clone(),
            target_turn_id: target_turn.map(str::to_string),
            status: SteeringStatus::Accepted,
            reason: None,
        },
        receipt,
        text: text.to_string(),
    }
}

#[derive(Debug)]
struct Run {
    counts: ReadCounts,
    requests: Vec<ProviderRequest>,
}

/// One turn over a seeded conversation, offered `corrections` (submission id, body) before the
/// first round. The counters are reset immediately before the turn, so they measure the turn.
async fn run_turn(
    root: &Path,
    label: &str,
    old_events: usize,
    seeded_corrections: usize,
    corrections: &[(&str, &str)],
) -> Run {
    let workspace = root.join(format!("workspace-{label}"));
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open(&root.join(format!("store-{label}")));
    let turn_identity = identity("branch:main").with_turn("turn:target");
    seed_history(&store, &turn_identity, old_events, seeded_corrections);

    let steering = Arc::new(SharedSteering::new());
    for (submission, body) in corrections {
        let receipt_id = format!("receipt:{}", submission.replace(':', "-"));
        let receipt = accept(&store, &turn_identity, submission, body, &receipt_id);
        assert!(
            steering.offer(steering_input(
                submission,
                receipt,
                body,
                Some("turn:target")
            )),
            "a running turn accepts a correction"
        );
    }

    let request_payload = json!({ "text": "do the work" });
    let user_receipt = accept(
        &store,
        &turn_identity,
        "submission:target",
        "do the work",
        "receipt:target",
    );
    let request = TurnRequest {
        identity: turn_identity.clone(),
        submission_id: "submission:target".to_string(),
        receipt: user_receipt,
        payload_digest: payload_digest(&request_payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "do the work".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let provider = Scripted::new(vec![text("done")]);
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(
            &root.join(format!("journal-{label}")),
        ));
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:steer-cost".to_string(),
            model_id: "model:steer-cost".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        },
    );
    store.reset_read_counts();
    let report = runner
        .run_turn(
            request,
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering,
            },
        )
        .await
        .expect("the turn runs");
    assert_eq!(report.answer, "done");
    Run {
        counts: store.read_counts(),
        requests: provider.requests(),
    }
}

/// The marginal cost of admitting `corrections` on a conversation with `old_events` earlier
/// records and `seeded` historical corrections on the same turn.
async fn marginal_cost(
    root: &Path,
    label: &str,
    old_events: usize,
    seeded: usize,
    corrections: &[(&str, &str)],
) -> (u64, u64, Run) {
    let baseline = run_turn(root, &format!("{label}-baseline"), old_events, seeded, &[]).await;
    let live = run_turn(
        root,
        &format!("{label}-live"),
        old_events,
        seeded,
        corrections,
    )
    .await;
    eprintln!(
        "[{label}] seeded old_events={old_events} seeded_corrections={seeded} baseline={:?} live={:?}",
        baseline.counts, live.counts
    );
    eprintln!(
        "[{label}] baseline requests={} live requests={}",
        baseline.requests.len(),
        live.requests.len()
    );
    for (which, run) in [("baseline", &baseline), ("live", &live)] {
        for (index, request) in run.requests.iter().enumerate() {
            let sections: Vec<&str> = request
                .messages
                .iter()
                .map(|message| message.text.as_str())
                .filter(|text| text.contains("[live context]"))
                .collect();
            let live_bytes: usize = sections.iter().map(|text| text.len()).sum();
            let steerings: usize = sections
                .iter()
                .map(|text| text.matches("goal.steering.").count())
                .sum();
            eprintln!(
                "[{which}] request {index}: messages={} live_section_bytes={live_bytes} \
                 restated_steering={steerings}",
                request.messages.len()
            );
            if !sections.is_empty() {
                assert!(
                    steerings <= pet_context::DEFAULT_KEEP_RECENT_TURNS as usize,
                    "{which}: the live section re-states {steerings} corrections; the window is \
                     the goal plus {} newest — the rest belongs to history",
                    pet_context::DEFAULT_KEEP_RECENT_TURNS
                );
            }
        }
    }
    (
        live.counts
            .full_log_rows
            .saturating_sub(baseline.counts.full_log_rows),
        live.counts
            .blob_reads
            .saturating_sub(baseline.counts.blob_reads),
        live,
    )
}

/// One admitted correction costs a bounded handful of rows — not the log, not the turn's
/// earlier corrections — at two different history sizes.
#[tokio::test(flavor = "multi_thread")]
async fn admitting_one_correction_costs_the_same_on_a_short_and_a_long_history() {
    let root = temp_root("one-correction");
    let live_text = "use the narrow reader instead of the whole log";
    let small = marginal_cost(&root, "small", 240, 40, &[("submission:live", live_text)]).await;
    let large = marginal_cost(&root, "large", 960, 160, &[("submission:live", live_text)]).await;

    // A correction writes a handful of events (intent + receipts + the served reply) and one
    // blob of its own. What it must never do is decode the branch log or re-read the turn's
    // historical correction blobs — those are 40 and 160 blobs respectively in the two runs.
    for (label, (delta_rows, delta_blobs, run)) in [("short", &small), ("long", &large)] {
        assert!(
            *delta_rows <= 8,
            "{label} history: admitting a correction decoded {delta_rows} whole-log rows \
             (counts {:?}) — the cost must be the correction, not the log",
            run.counts
        );
        assert!(
            *delta_blobs <= 3,
            "{label} history: admitting a correction read {delta_blobs} blobs (counts {:?}) — \
             one blob per admitted correction, not one per historical correction",
            run.counts
        );
    }
    assert!(
        large.0 <= small.0 + 8,
        "the cost of admitting must not grow with the history: short {small:?} vs long {large:?}"
    );

    // The cost dropped; the correction still reached the model.
    let requests = &small.2.requests;
    assert_eq!(requests.len(), 1, "one round answered");
    let joined: String = requests[0]
        .messages
        .iter()
        .map(|message| message.text.as_str())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        joined.contains(live_text),
        "the admitted correction belongs in the request: {joined}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// Two corrections cost two facts, not the log either.
#[tokio::test(flavor = "multi_thread")]
async fn a_batch_of_corrections_costs_its_own_facts() {
    let root = temp_root("batch");
    let corrections = [
        ("submission:first", "first correction text"),
        ("submission:second", "second correction text"),
    ];
    let (delta_rows, delta_blobs, run) = marginal_cost(&root, "batch", 240, 40, &corrections).await;
    assert!(
        delta_rows <= 12,
        "two corrections decoded {delta_rows} whole-log rows (counts {:?})",
        run.counts
    );
    assert!(
        delta_blobs <= 4,
        "one blob per admitted correction, not one per historical correction: {delta_blobs} \
         (counts {:?})",
        run.counts
    );
    let _ = std::fs::remove_dir_all(&root);
}

mod live_record_lineage_cost {
    use super::*;
    use pet_kernel::event::Category;
    use pet_kernel::ports::{ToolCallDraft, Usage};

    struct LiveBlockScript {
        limits: ModelLimits,
        store: Store,
        identity: Identity,
        steering: Arc<SharedSteering>,
        mid_steer: SteeringInput,
        requests: Mutex<Vec<ProviderRequest>>,
        calls: std::sync::atomic::AtomicUsize,
    }

    impl LiveBlockScript {
        fn publish_block(
            &self,
            event_id: &str,
            key: &str,
            value: &str,
            revision: u64,
            retired: bool,
        ) {
            self.store
                .append_events(vec![NewEvent::new(
                    event_id,
                    Category::LiveContextBlock,
                    &self.identity,
                    json!({
                        "key": key,
                        "value": value,
                        "revision": revision,
                        "retired": retired,
                    }),
                )])
                .expect("append live block");
            let through = self
                .store
                .durable_high_watermark(&self.identity.session_id, &self.identity.branch_id)
                .expect("watermark");
            self.store
                .publish_through(&self.identity.session_id, &self.identity.branch_id, through)
                .expect("publish live block");
        }
    }

    impl Provider for LiveBlockScript {
        fn provider_id(&self) -> &str {
            "provider:steer-cost"
        }

        fn model_limits(&self) -> Option<ModelLimits> {
            Some(self.limits)
        }

        fn model_capabilities(&self) -> Option<ModelCapabilities> {
            Some(ModelCapabilities::declared(
                self.limits,
                CapabilityState::Supported,
                CapabilityState::Supported,
                CapabilityState::Unknown,
            ))
        }

        fn stream<'a>(
            &'a self,
            request: ProviderRequest,
            sink: &'a mut dyn ProviderSink,
            _cancel: CancelToken,
        ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
            self.requests
                .lock()
                .expect("requests")
                .push(request.clone());
            if request
                .messages
                .iter()
                .any(|message| message.text.contains("You are compacting earlier turns"))
            {
                sink.on_text(r#"{"unfinished":[]}"#);
                sink.on_usage(Usage::reported(10, 5));
                return Box::pin(async move {
                    Ok(ProviderOutcome {
                        finish_reason: FinishReason::Stop,
                        usage: Usage::reported(10, 5),
                        text: r#"{"unfinished":[]}"#.to_string(),
                        reasoning: String::new(),
                        tool_calls: Vec::new(),
                        attempts: 1,
                    })
                });
            }
            let round = self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            match round {
                0 => {
                    self.publish_block(
                        "event:mid-plan-1",
                        pet_context::LIVE_KEY_PLAN,
                        "plan written during round 0",
                        2,
                        false,
                    );
                    assert!(self.steering.offer(self.mid_steer.clone()));
                }
                1 => {
                    self.publish_block(
                        "event:mid-plan-2",
                        pet_context::LIVE_KEY_PLAN,
                        "plan revised after round 1",
                        4,
                        false,
                    );
                    self.publish_block(
                        "event:mid-extra-retired",
                        "custom.background.extra",
                        "extra background",
                        2,
                        true,
                    );
                }
                _ => {}
            }
            let outcome = if round < 3 {
                let call = ToolCallDraft {
                    call_index: 0,
                    tool_name: "fs.read".to_string(),
                    arguments: json!({ "path": "notes.txt" }),
                };
                sink.on_tool_call(call.clone());
                ProviderOutcome {
                    finish_reason: FinishReason::ToolUse,
                    usage: Usage::reported(10, 5),
                    text: String::new(),
                    reasoning: String::new(),
                    tool_calls: vec![call],
                    attempts: 1,
                }
            } else {
                sink.on_text("done");
                ProviderOutcome {
                    finish_reason: FinishReason::Stop,
                    usage: Usage::reported(10, 5),
                    text: "done".to_string(),
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                }
            };
            Box::pin(async move {
                sink.on_usage(outcome.usage.clone());
                Ok(outcome)
            })
        }
    }

    fn live_sections(request: &ProviderRequest) -> String {
        request
            .messages
            .iter()
            .filter(|message| message.text.contains(pet_context::LIVE_BLOCK_MARKER))
            .map(|message| message.text.as_str())
            .collect::<Vec<_>>()
            .join("\n")
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn long_truncated_turn_does_not_decode_full_lineage_for_live_blocks_every_round() {
        let root = temp_root("long-truncated-live-records");
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::write(workspace.join("notes.txt"), b"short note").expect("notes");
        let store = open(&root.join("store"));
        let turn_identity = identity("branch:main").with_turn("turn:target");
        let branch_identity = identity("branch:main");

        let goal_blob = store.put_blob(b"seeded original goal").expect("goal blob");
        let mut rows = vec![
            NewEvent::new(
                "event:seed-goal",
                Category::UserIntent,
                &branch_identity,
                json!({
                    "submissionId": "submission:seed-goal",
                    "acceptanceReceiptRef": "receipt:seed-goal",
                    "intentKind": "user_message",
                    "sourceKind": "ui",
                    "payloadDigest": payload_digest(&json!({ "text": "seeded original goal" })).expect("digest"),
                    "canonicalizationVersion": "g1-cjson-v1",
                    "contentRef": {
                        "blobId": format!("blob:{}", goal_blob.digest),
                        "digest": goal_blob.digest,
                        "totalBytes": goal_blob.total_bytes,
                        "durability": "fsynced",
                        "reachable": true,
                    },
                }),
            ),
            NewEvent::new(
                "event:seed-constraint",
                Category::LiveContextBlock,
                &branch_identity,
                json!({
                    "key": pet_context::LIVE_KEY_CONSTRAINTS,
                    "value": "early constraint value",
                    "revision": 3,
                    "retired": false,
                }),
            ),
            NewEvent::new(
                "event:seed-plan",
                Category::LiveContextBlock,
                &branch_identity,
                json!({
                    "key": pet_context::LIVE_KEY_PLAN,
                    "value": "early plan value",
                    "revision": 1,
                    "retired": false,
                }),
            ),
            NewEvent::new(
                "event:seed-extra",
                Category::LiveContextBlock,
                &branch_identity,
                json!({
                    "key": "custom.background.extra",
                    "value": "extra background",
                    "revision": 1,
                    "retired": false,
                }),
            ),
        ];
        for index in 0..4_400 {
            rows.push(NewEvent::new(
                format!("event:seed-noise-{index}"),
                Category::Branch,
                &branch_identity,
                json!({
                    "kind": "async_consumed",
                    "requestId": format!("request:seed-noise-{index}"),
                    "receipt": format!("noise:{index}"),
                }),
            ));
        }
        store.append_events(rows).expect("seed rows");
        let through = store
            .durable_high_watermark(&turn_identity.session_id, &turn_identity.branch_id)
            .expect("watermark");
        store
            .publish_through(&turn_identity.session_id, &turn_identity.branch_id, through)
            .expect("publish seed");

        let mid_receipt = accept(
            &store,
            &turn_identity,
            "submission:mid-steer",
            "mid-turn steer body",
            "receipt:mid-steer",
        );
        let mid_steer = steering_input(
            "submission:mid-steer",
            mid_receipt,
            "mid-turn steer body",
            Some("turn:target"),
        );

        let steering = Arc::new(SharedSteering::new());
        let provider = Arc::new(LiveBlockScript {
            limits: ModelLimits::declared(131_072, 4_096).expect("limits"),
            store: store.clone(),
            identity: branch_identity,
            steering: steering.clone(),
            mid_steer,
            requests: Mutex::new(Vec::new()),
            calls: std::sync::atomic::AtomicUsize::new(0),
        });
        let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
            .journal_root(&pet_kernel::paths::display_path(&root.join("journal")));
        let runner = TurnRunner::new(
            store.clone(),
            provider.clone(),
            pet_tools::registry(&workspace),
            policy,
            Arc::new(ProcessVerifier::new()),
            LoopConfig {
                provider_id: "provider:steer-cost".to_string(),
                model_id: "model:steer-cost".to_string(),
                mode: PermissionMode::Interactive,
                interactive: true,
                ui_available: true,
                ..LoopConfig::default()
            },
        );

        let request_payload = json!({ "text": "start the long work" });
        let receipt = accept(
            &store,
            &turn_identity,
            "submission:target",
            "start the long work",
            "receipt:target",
        );
        let request = TurnRequest {
            identity: turn_identity,
            submission_id: "submission:target".to_string(),
            receipt,
            payload_digest: payload_digest(&request_payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "start the long work".to_string(),
            verification: None,
            attachments: Vec::new(),
        };
        store.reset_read_counts();
        let report = runner
            .run_turn(
                request,
                TurnControl {
                    cancel: CancelToken::new(),
                    display: Arc::new(NullDisplay),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering,
                },
            )
            .await
            .expect("turn runs");
        assert_eq!(report.answer, "done");
        let counts = store.read_counts();
        let requests = provider.requests.lock().expect("requests").clone();
        let work_requests: Vec<&ProviderRequest> = requests
            .iter()
            .filter(|request| {
                !request
                    .messages
                    .iter()
                    .any(|message| message.text.contains("You are compacting earlier turns"))
            })
            .collect();
        let live_texts: Vec<String> = work_requests
            .iter()
            .map(|request| live_sections(request))
            .collect();
        let projection_bytes: usize = requests
            .iter()
            .map(|r| {
                serde_json::to_vec(&r.messages)
                    .expect("serialize messages")
                    .len()
            })
            .sum();
        eprintln!(
            "long-truncated turn: requests={} event_rows={} full_log_rows={} blob_reads={} projection_bytes={}",
            requests.len(),
            counts.event_rows,
            counts.full_log_rows,
            counts.blob_reads,
            projection_bytes
        );
        for (index, section) in live_texts.iter().enumerate() {
            eprintln!("round {index} live section bytes={}", section.len());
            assert!(
                section.contains("seeded original goal")
                    && section.contains("early constraint value"),
                "round {index} keeps original goal and early recorded constraint: {section}"
            );
            assert_eq!(
                section.contains("plan written during round 0")
                    || section.contains("plan revised after round 1"),
                index >= 1,
                "round {index} plan visibility matches when the write landed: {section}"
            );
            assert_eq!(
                section.contains("plan revised after round 1"),
                index >= 2,
                "round {index} higher revision visibility: {section}"
            );
            assert_eq!(
                section.contains("mid-turn steer body"),
                index >= 1,
                "round {index} mid-turn steering visibility: {section}"
            );
        }
        assert_eq!(work_requests.len(), 4, "four work rounds ran");
        // Excluding `read_all_events` rows (counted in both `event_rows` and `full_log_rows`,
        // and driven by unrelated reconcile/evidence passes), the remaining reads are the
        // bounded 4000-row assembly windows plus small category/id reads. Full-lineage
        // rescans in `live_blocks` add a whole ~4.4k-row lineage on top of that per call.
        let non_full_log_rows = counts.event_rows.saturating_sub(counts.full_log_rows);
        assert!(
            non_full_log_rows < 50_000,
            "turn decoded {non_full_log_rows} non-full-log rows across 4 work rounds \
             (full lineage rescans present); counts={counts:?}"
        );
        let _ = std::fs::remove_dir_all(&root);
    }
}
