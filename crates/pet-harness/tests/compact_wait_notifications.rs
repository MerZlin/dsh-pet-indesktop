//! Deterministic ordering tests for the branch-operation registry's notification-driven wait.
//!
//! These tests never sleep to make a race happen. Each window is held open by a failpoint seam
//! or by a held recall reservation; the waiter is released only when the test has deliberately
//! landed the state change on the other side of that window. A missing wakeup therefore fails
//! by timing out on the join guard, not by becoming flaky through timing.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::ports::{
    BoxFut, FinishReason, ModelLimits, Provider, ProviderError, ProviderOutcome, ProviderRequest,
    ProviderSink, Usage,
};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_store::{NewEvent, Store};

const PROFILE: &str = "profile:compact-wait";
const INSTANCE: &str = "instance:compact-wait";
const BACKEND: &str = "backend:local-harness";
const SESSION: &str = "session:compact-wait";
const BRANCH: &str = "branch:main";
const EPOCH: u64 = 1;

const SUMMARY_ANSWER: &str =
    r#"{"unfinished":["the final check was not run"],"facts":[],"decisions":[]}"#;

static SEAM_TEST_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

struct ProbeProvider {
    summary_calls: AtomicUsize,
    main_calls: AtomicUsize,
}

impl ProbeProvider {
    fn new() -> ProbeProvider {
        ProbeProvider {
            summary_calls: AtomicUsize::new(0),
            main_calls: AtomicUsize::new(0),
        }
    }
}

fn is_summary_request(request: &ProviderRequest) -> bool {
    request
        .messages
        .iter()
        .any(|message| message.text.starts_with(pet_context::SUMMARY_REQUEST_RULE))
}

impl Provider for ProbeProvider {
    fn provider_id(&self) -> &str {
        "provider:compact-wait-probe"
    }

    fn default_model_id(&self) -> &str {
        "model:compact-wait-probe"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits {
            context_window: 60_000,
            max_output_tokens: 2_000,
        })
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        let summary = is_summary_request(&request);
        if summary {
            self.summary_calls.fetch_add(1, Ordering::SeqCst);
        } else {
            self.main_calls.fetch_add(1, Ordering::SeqCst);
        }
        Box::pin(async move {
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            let text = if summary {
                SUMMARY_ANSWER.to_string()
            } else {
                "main answer".to_string()
            };
            let usage = Usage::reported(20, 4);
            sink.on_text(&text);
            sink.on_usage(usage.clone());
            Ok(ProviderOutcome {
                finish_reason: FinishReason::Stop,
                usage,
                text,
                reasoning: String::new(),
                tool_calls: Vec::new(),
                attempts: 1,
            })
        })
    }
}

/// One armed failpoint seam that is always released on drop, including on assertion failure.
struct Seam {
    inner: pet_kernel::failpoint::Seam,
}

impl Seam {
    fn arm(name: &str) -> Seam {
        Seam {
            inner: pet_kernel::failpoint::arm(name),
        }
    }

    fn wait_hit(&self, what: &str) {
        assert!(
            self.inner.wait_hit(Duration::from_secs(10)),
            "timed out waiting for {what} to reach its seam"
        );
    }

    fn release(&self) {
        self.inner.release();
    }
}

impl Drop for Seam {
    fn drop(&mut self) {
        self.inner.release();
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-compact-wait-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn harness_with(root: &Path, provider: Arc<ProbeProvider>) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = PROFILE.to_string();
    config.instance_id = INSTANCE.to_string();
    config.instance_epoch = EPOCH;
    config.backend_id = BACKEND.to_string();
    Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_provider(provider),
    )
}

fn identity(session: &str, branch: &str) -> Identity {
    Identity::new(PROFILE, INSTANCE, EPOCH, BACKEND, session, branch)
}

fn digest(seed: char) -> String {
    format!("sha256:{}", seed.to_string().repeat(64))
}

fn reference(seed: char, preview: &str) -> Value {
    let digest = digest(seed);
    json!({
        "blobId": format!("blob:{digest}"),
        "digest": digest,
        "totalBytes": preview.len(),
        "preview": preview,
        "durability": "fsynced",
        "reachable": true,
    })
}

fn seeded_body(label: &str, seed: u64) -> String {
    format!("{label} {seed} {}", "x".repeat(1_200))
}

fn seed_turns(store: &Store, turns: u64) {
    let mut events = Vec::new();
    for turn in 0..turns {
        let turn_id = format!("turn:seed{}", turn + 1);
        let identity = identity(SESSION, BRANCH).with_turn(&turn_id);
        let task = seeded_body("seeded task", turn + 1);
        events.push(NewEvent::new(
            format!("event:seed{}-user", turn + 1),
            Category::UserIntent,
            &identity,
            json!({
                "submissionId": format!("submission:seed{}", turn + 1),
                "acceptanceReceiptRef": format!("receipt:seed{}", turn + 1),
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": digest('a'),
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": reference('b', &task),
            }),
        ));
        events.push(NewEvent::new(
            format!("event:seed{}-answer", turn + 1),
            Category::ModelMessage,
            &identity,
            json!({
                "requestId": format!("request:seed{}", turn + 1),
                "providerId": "test-scripted",
                "modelId": "test-model",
                "finishReason": "stop",
                "blocks": [{"kind": "text", "text": seeded_body("seeded answer", turn + 1)}],
            }),
        ));
    }
    let written = store.append_events(events).expect("seed events");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(SESSION, BRANCH, last)
        .expect("publish seeds");
}

fn events_of(harness: &Harness) -> Vec<EventEnvelope> {
    harness
        .store()
        .read_all_events(SESSION, BRANCH)
        .expect("events readable")
}

fn compactions_of(harness: &Harness) -> Vec<EventEnvelope> {
    events_of(harness)
        .into_iter()
        .filter(|event| event.category == Category::ContextCompaction)
        .collect()
}

async fn run_main_turn(harness: &Arc<Harness>, turn: &str, text: &str) {
    let identity = identity(SESSION, BRANCH).with_turn(turn);
    let submission = format!("submission:{}", turn.replace(':', "-"));
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    harness
        .run_once(identity, &submission, &json!({"text": text}), control)
        .await
        .expect("main turn completes");
}

fn user_event(harness: &Harness, turn_id: &str) -> EventEnvelope {
    events_of(harness)
        .into_iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.identity.turn_id.as_deref() == Some(turn_id)
        })
        .unwrap_or_else(|| panic!("no user intent for {turn_id}"))
}

async fn join_with_timeout<T>(task: tokio::task::JoinHandle<T>, what: &str) -> T {
    tokio::time::timeout(Duration::from_secs(10), task)
        .await
        .unwrap_or_else(|_| panic!("{what} did not finish; a notification was lost or ignored"))
        .expect("task panics")
}

fn cleanup(root: &Path) {
    let _ = std::fs::remove_dir_all(root);
}

fn blob_file_count(root: &Path) -> usize {
    fn walk(path: &Path) -> usize {
        let Ok(entries) = std::fs::read_dir(path) else {
            return 0;
        };
        entries
            .filter_map(Result::ok)
            .map(|entry| {
                let path = entry.path();
                if path.is_dir() {
                    walk(&path)
                } else if path.is_file() {
                    1
                } else {
                    0
                }
            })
            .sum()
    }
    walk(root)
}

/// A release that happened before the waiter subscribed is already reflected in the state the
/// waiter checks; there is nothing to wait for and no notification to lose.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn release_notification_before_waiter_subscribes_does_not_strand_compact() {
    let _serial = SEAM_TEST_LOCK.lock().await;
    let root = temp_root("early-release");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider);
    seed_turns(harness.store(), 8);

    let reservation = harness
        .reserve_recall_for_tests(SESSION, BRANCH)
        .expect("recall registration reserved");
    drop(reservation);

    let compact_harness = Arc::clone(&harness);
    let compact = tokio::spawn(async move {
        compact_harness
            .compact_session(SESSION, Some(BRANCH), CancelToken::new())
            .await
    });
    let outcome = join_with_timeout(compact, "compact after an early release")
        .await
        .expect("early release leaves the branch usable");
    assert_eq!(outcome.status, "completed");
    assert_eq!(compactions_of(&harness).len(), 1);
    cleanup(&root);
}

/// The release notification lands after the waiter checked "recall still held" and before it
/// awaits. A `watch` receiver created before that check retains the unseen version, so the
/// subsequent `changed()` resolves immediately instead of waiting forever.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn notification_between_wait_check_and_suspend_is_not_lost() {
    let _serial = SEAM_TEST_LOCK.lock().await;
    let root = temp_root("lost-wakeup-window");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider);
    seed_turns(harness.store(), 8);
    let reservation = harness
        .reserve_recall_for_tests(SESSION, BRANCH)
        .expect("recall registration reserved");

    let compact_seam = Seam::arm("compact.wait.after_check_before_wait");
    let compact_harness = Arc::clone(&harness);
    let compact = tokio::spawn(async move {
        compact_harness
            .compact_session(SESSION, Some(BRANCH), CancelToken::new())
            .await
    });
    compact_seam.wait_hit("compact between its wait check and suspension");

    // This is the lost-notification window: release and notify while the waiter is paused
    // after its state check and before it awaits the change notification.
    drop(reservation);
    compact_seam.release();

    let outcome = join_with_timeout(compact, "compact after release in the check/await window")
        .await
        .expect("the branch is free after the release");
    assert_eq!(outcome.status, "completed");
    assert_eq!(compactions_of(&harness).len(), 1);
    cleanup(&root);
}

/// Cancelling while the recall registration is still held wakes the waiter through the cancel
/// token's own notification; no release is needed for cancellation to be observed.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn cancellation_wakes_compact_while_recall_registration_is_still_held() {
    let _serial = SEAM_TEST_LOCK.lock().await;
    let root = temp_root("cancel-alone");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider);
    seed_turns(harness.store(), 8);
    let reservation = harness
        .reserve_recall_for_tests(SESSION, BRANCH)
        .expect("recall registration reserved");
    let cancel = CancelToken::new();
    let cancel_clone = cancel.clone();

    let compact_seam = Seam::arm("compact.wait.after_check_before_wait");
    let compact_harness = Arc::clone(&harness);
    let compact = tokio::spawn(async move {
        compact_harness
            .compact_session(SESSION, Some(BRANCH), cancel_clone)
            .await
    });
    compact_seam.wait_hit("compact between its wait check and suspension");
    compact_seam.release();
    cancel.cancel("user_dismissed", "2026-12-21T00:00:00.000Z");

    let outcome = join_with_timeout(compact, "cancelled waiter")
        .await
        .expect("cancellation is a result");
    assert_eq!(outcome.status, "cancelled");
    assert!(compactions_of(&harness).is_empty());
    drop(reservation);
    cleanup(&root);
}

/// When cancellation and the release notification are both ready before the waiter resumes,
/// cancellation wins deterministically: no cut is written.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn cancel_wins_the_race_against_release() {
    let _serial = SEAM_TEST_LOCK.lock().await;
    let root = temp_root("cancel-release-race");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider);
    seed_turns(harness.store(), 8);
    let reservation = harness
        .reserve_recall_for_tests(SESSION, BRANCH)
        .expect("recall registration reserved");
    let cancel = CancelToken::new();
    let cancel_clone = cancel.clone();

    let compact_seam = Seam::arm("compact.wait.after_check_before_wait");
    let compact_harness = Arc::clone(&harness);
    let compact = tokio::spawn(async move {
        compact_harness
            .compact_session(SESSION, Some(BRANCH), cancel_clone)
            .await
    });
    compact_seam.wait_hit("compact between its wait check and suspension");

    // Both facts become ready while the waiter is paused; the select is cancel-biased.
    drop(reservation);
    cancel.cancel("user_dismissed", "2026-12-21T00:00:00.000Z");
    compact_seam.release();

    let outcome = join_with_timeout(compact, "cancel/release race")
        .await
        .expect("cancellation is a result");
    assert_eq!(outcome.status, "cancelled");
    assert!(compactions_of(&harness).is_empty());
    cleanup(&root);
}

/// A branch-change notification wakes a compact waiter immediately even while the recall
/// registration is still held: the waiter re-checks the head and returns `branch_changed`
/// without waiting for the registration to be released.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn branch_change_wakes_compact_before_recall_registration_releases() {
    let _serial = SEAM_TEST_LOCK.lock().await;
    let root = temp_root("branch-change-wake");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider);
    seed_turns(harness.store(), 8);
    run_main_turn(&harness, "turn:race-anchor", "take this back").await;
    let anchor = user_event(&harness, "turn:race-anchor");
    let reservation = harness
        .reserve_recall_for_tests(SESSION, BRANCH)
        .expect("recall registration reserved");

    let compact_seam = Seam::arm("compact.wait.after_check_before_wait");
    let compact_harness = Arc::clone(&harness);
    let compact = tokio::spawn(async move {
        compact_harness
            .compact_session(SESSION, Some(BRANCH), CancelToken::new())
            .await
    });
    compact_seam.wait_hit("compact waiting for the recall registration");
    compact_seam.release();

    let parent_identity = identity(SESSION, BRANCH);
    let request = pet_store::BranchForkRequest::recall(
        &parent_identity,
        "event:fork-wake",
        "branch:wake-child",
        "turn:race-anchor",
        &anchor.event_id,
    );
    let fork = harness
        .store()
        .record_branch_fork(request)
        .expect("the fork declaration is durable");
    assert_eq!(fork.parent_branch_id, BRANCH);
    harness.notify_branch_changed_for_tests();

    let stale = join_with_timeout(compact, "compact woken by branch change")
        .await
        .expect_err("the forked parent is stale");
    assert_eq!(stale.code, pet_rpc::RpcCode::ProtocolViolation);
    let data = stale.data.as_ref().expect("stale error data");
    assert_eq!(data["reason"], json!("branch_changed"));
    assert_eq!(data["stale"], json!(true));
    assert!(compactions_of(&harness).is_empty());
    // The reservation was still held when compact returned; release it only now.
    drop(reservation);
    cleanup(&root);
}

/// Another thread holds the branch publication gate while compact waits to publish its cut;
/// the caller cancels before the gate is released. The compaction must observe cancellation
/// inside the gate before writing any summary/raw blob or the cut event, and report `cancelled`.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn cancel_while_waiting_for_publication_gate_writes_nothing() {
    let _serial = SEAM_TEST_LOCK.lock().await;
    let root = temp_root("gate-wait-cancel");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider);
    seed_turns(harness.store(), 8);
    let events_before = events_of(&harness).len();
    let blobs_before = blob_file_count(harness.store().blobs().root());

    let store = harness.store().clone();
    let (held_tx, held_rx) = std::sync::mpsc::channel();
    let (release_tx, release_rx) = std::sync::mpsc::channel();
    let holder = std::thread::spawn(move || {
        store
            .with_branch_publish_lock(
                SESSION,
                BRANCH,
                |_gate| -> Result<(), pet_store::StoreError> {
                    held_tx.send(()).expect("signal gate held");
                    release_rx.recv().expect("wait to release gate");
                    Ok(())
                },
            )
            .expect("holder releases gate")
    });
    held_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("another thread acquired the publication gate");

    let gate_seam = Seam::arm("compaction.record.before_publish_gate");
    let inside_seam = Seam::arm("compaction.record.inside_publish_gate");
    let cancel = CancelToken::new();
    let cancel_clone = cancel.clone();
    let compact_harness = Arc::clone(&harness);
    let compact = tokio::spawn(async move {
        compact_harness
            .compact_session(SESSION, Some(BRANCH), cancel_clone)
            .await
    });
    gate_seam.wait_hit("compact after its pre-gate check and before the publication gate");

    // The token is cancelled while the publication gate is still held; compact cannot have
    // entered the gate closure yet. Releasing the seam lets it block on that gate.
    cancel.cancel("user_dismissed", "2026-12-21T00:00:00.000Z");
    gate_seam.release();

    // Release the holder only after compact is contending for the gate; the inside seam can
    // only be reached after the holder unlocked it.
    release_tx
        .send(())
        .expect("release the held publication gate");
    holder.join().expect("holder thread joins");
    inside_seam.wait_hit("compact inside the publication gate after waiting for it");
    inside_seam.release();

    let outcome = join_with_timeout(compact, "compact cancelled on the publication gate")
        .await
        .expect("cancellation is a result");
    assert_eq!(outcome.status, "cancelled");
    assert_eq!(
        events_of(&harness).len(),
        events_before,
        "no cut event (or any other record) may be written"
    );
    assert!(compactions_of(&harness).is_empty());
    assert_eq!(
        blob_file_count(harness.store().blobs().root()),
        blobs_before,
        "no summary or folded-records blob may be written"
    );
    cleanup(&root);
}

/// The same generation with no cancellation still publishes normally through the guarded gate.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn same_generation_publication_is_not_cancelled_by_the_gate_check() {
    let _serial = SEAM_TEST_LOCK.lock().await;
    let root = temp_root("gate-normal-publish");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider);
    seed_turns(harness.store(), 8);
    let events_before = events_of(&harness).len();
    let blobs_before = blob_file_count(harness.store().blobs().root());

    let gate_seam = Seam::arm("compaction.record.before_publish_gate");
    let compact_harness = Arc::clone(&harness);
    let compact = tokio::spawn(async move {
        compact_harness
            .compact_session(SESSION, Some(BRANCH), CancelToken::new())
            .await
    });
    gate_seam.wait_hit("compact before the publication gate");
    gate_seam.release();

    let outcome = join_with_timeout(compact, "normal publication")
        .await
        .expect("same-generation publication completes");
    assert_eq!(outcome.status, "completed");
    assert_eq!(compactions_of(&harness).len(), 1);
    assert_eq!(events_of(&harness).len(), events_before + 1);
    assert!(
        blob_file_count(harness.store().blobs().root()) > blobs_before,
        "the normal publication still writes its summary and folded-records blobs"
    );
    cleanup(&root);
}

/// The recall/fork reservation wait is also notification-driven: a release landing between its
/// state check and its await is retained by the same watch version, and the recall then runs.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn recall_reservation_wait_is_notified_without_polling() {
    let _serial = SEAM_TEST_LOCK.lock().await;
    let root = temp_root("recall-wait");
    let provider = Arc::new(ProbeProvider::new());
    let harness = harness_with(&root, provider);
    seed_turns(harness.store(), 8);
    run_main_turn(&harness, "turn:wait-anchor", "take this back later").await;
    let anchor = user_event(&harness, "turn:wait-anchor");
    let reservation = harness
        .reserve_recall_for_tests(SESSION, BRANCH)
        .expect("recall registration reserved");

    let wait_seam = Seam::arm("recall.reserve.after_check_before_wait");
    let recall_harness = Arc::clone(&harness);
    let recall_identity = identity(SESSION, BRANCH).with_turn("turn:wait-anchor");
    let recall_anchor = anchor.event_id.clone();
    let recall = tokio::spawn(async move {
        recall_harness
            .recall_message(&recall_identity, &recall_anchor)
            .await
    });
    wait_seam.wait_hit("recall waiting for another branch reservation");

    // Release in the check/await window of the recall waiter itself.
    drop(reservation);
    wait_seam.release();

    let outcome = join_with_timeout(recall, "recall after reservation release")
        .await
        .expect("recall is a result");
    assert_eq!(outcome.status, "forked", "{outcome:?}");
    cleanup(&root);
}
