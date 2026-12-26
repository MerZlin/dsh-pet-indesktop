//! The public manual-compaction entry point.
//!
//! It reuses the loop's one compaction pipeline (`TurnSession::build_context`): the cut is
//! chosen by `pet_context::assemble_with_live_blocks`, the summary is requested through the
//! same `model_call` bookkeeping and adopted by `adopt_semantic_summary`, and the durable
//! record is written by `TurnSession::record_compaction`. Nothing here derives a second
//! summary or chooses its own cut.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

use pet_context::SummarySource;
use pet_kernel::event::{Category, CompactionReason};
use pet_kernel::{BlobRef, CancelToken, Identity};

use super::context::CONTEXT_EVENT_WINDOW;
use super::{TurnRunner, TurnSession};
use crate::{DisplaySink, LoopError};

static COMPACTION_SEQUENCE: AtomicU64 = AtomicU64::new(0);

/// The durable facts of one cut a manual compaction recorded.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SessionCompactionRecord {
    pub event_id: String,
    pub sequence: u64,
    pub context_revision: u64,
    pub reason: CompactionReason,
    pub summary_ref: BlobRef,
    pub from_sequence: u64,
    pub to_sequence: u64,
    pub summary_source: SummarySource,
    pub summary_fallback: Option<String>,
}

/// What one manual compaction call did.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SessionCompaction {
    /// A new cut was chosen and its `context_compaction` record is durable.
    Completed(SessionCompactionRecord),
    /// There was no conversation history, or no legal boundary to fold.
    Empty { detail: Option<String> },
    /// The caller's token stopped this compaction before any cut was recorded.
    Cancelled,
    /// The branch's history moved while the summary was being produced (a fork changed the
    /// active head, or a concurrent write moved its watermark). No cut record was written, and
    /// a fork that won against this attempt therefore has no in-progress cut to inherit.
    Stale { detail: String },
}

impl TurnRunner {
    /// Runs one manual compaction for `identity`'s session and branch.
    ///
    /// The caller's [factories] own the busy/in-flight lock: this entry point is safe only
    /// when the branch is not running a turn and no other compaction holds it. It never
    /// creates a turn row, user intent or model message; the only durable record a
    /// successful call adds is one published `context_compaction` event.
    pub async fn compact_session(
        &self,
        identity: &Identity,
        cancel: CancelToken,
        display: Arc<dyn DisplaySink>,
    ) -> Result<SessionCompaction, LoopError> {
        if cancel.is_cancelled() {
            return Ok(SessionCompaction::Cancelled);
        }
        let head = self.store.current_history_head(identity)?;
        if head.as_deref() != Some(identity.branch_id.as_str()) {
            return Ok(SessionCompaction::Stale {
                detail: format!(
                    "branch {} is not the active history head (current head: {})",
                    identity.branch_id,
                    head.as_deref().unwrap_or("<none>")
                ),
            });
        }
        let history = self.store.canonical_history(
            &identity.session_id,
            &identity.branch_id,
            CONTEXT_EVENT_WINDOW,
        )?;
        if !history.events.iter().any(|event| {
            matches!(
                event.category,
                Category::UserIntent | Category::ModelMessage
            )
        }) {
            return Ok(SessionCompaction::Empty {
                detail: Some("no_history".to_string()),
            });
        }
        let snapshot = self.snapshot_for_turn(Some(&identity.session_id))?;
        let durable = self
            .store
            .latest_context_projection(&identity.session_id, &identity.branch_id)?;
        let mut session_identity = identity.clone();
        session_identity.turn_id = None;
        session_identity.request_id = None;
        if session_identity.operation_id.is_none() {
            let ordinal = COMPACTION_SEQUENCE.fetch_add(1, Ordering::SeqCst) + 1;
            session_identity.operation_id = Some(format!(
                "operation:compact-{}-{ordinal}",
                pet_kernel::time::now_epoch_millis()
            ));
        }
        let mut session = TurnSession::for_compaction(
            self,
            session_identity,
            cancel.clone(),
            display,
            snapshot.snapshot,
            durable,
        );
        let limits = session.model_limits()?;
        let state = match session.build_context(limits, false).await {
            Ok(state) => state,
            Err(LoopError::Store(pet_store::StoreError::BranchUnrecoverable {
                reason,
                detail,
                ..
            })) if reason == super::context::STALE_REASON => {
                return Ok(SessionCompaction::Stale { detail });
            }
            Err(error) => return Err(error),
        };
        // Decide the final cancellation outcome before shaping the result. A recorded cut
        // means the publication-gate critical section already passed its cancellation check
        // and committed the event; a token cancelled after that commit cannot be reported as
        // `cancelled` (which means no cut was recorded), so the durable record is the answer.
        // With no record, either the compaction's own cancelled flag or the caller token
        // yields `cancelled`.
        let cancelled = session.compaction_cancelled || cancel.is_cancelled();
        match (session.recorded_compaction.clone(), cancelled) {
            (Some(record), _) => return Ok(SessionCompaction::Completed(record)),
            (None, true) => return Ok(SessionCompaction::Cancelled),
            (None, false) => {}
        }
        let detail = state
            .fold_declined
            .as_ref()
            .map(|decline| decline.reason.as_str().to_string());
        Ok(SessionCompaction::Empty { detail })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{LoopConfig, NullDisplay};
    use pet_kernel::event::EventEnvelope;
    use pet_kernel::ports::{
        BoxFut, FinishReason, ModelLimits, Provider, ProviderError, ProviderOutcome,
        ProviderRequest, ProviderSink, ToolRegistry, Usage,
    };
    use pet_kernel::Identity;
    use pet_permission::PolicyConfig;
    use pet_store::{NewEvent, Store, StoreOptions};
    use serde_json::json;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Mutex;
    use tokio::sync::Semaphore;

    const SUMMARY_ANSWER: &str = r#"{"unfinished":["finish the check"],"facts":[],"decisions":[]}"#;

    struct TestProvider {
        requests: Mutex<Vec<ProviderRequest>>,
        summary_calls: AtomicUsize,
        summary_hold: Mutex<Option<Arc<Semaphore>>>,
    }

    impl TestProvider {
        fn new() -> TestProvider {
            TestProvider {
                requests: Mutex::new(Vec::new()),
                summary_calls: AtomicUsize::new(0),
                summary_hold: Mutex::new(None),
            }
        }

        fn hold_summary(&self, gate: Arc<Semaphore>) {
            *self.summary_hold.lock().expect("summary hold") = Some(gate);
        }

        fn summary_calls(&self) -> usize {
            self.summary_calls.load(Ordering::SeqCst)
        }

        fn summary_requests(&self) -> Vec<ProviderRequest> {
            self.requests
                .lock()
                .expect("requests")
                .iter()
                .filter(|request| is_summary(request))
                .cloned()
                .collect()
        }
    }

    fn is_summary(request: &ProviderRequest) -> bool {
        request
            .messages
            .iter()
            .any(|message| message.text.starts_with(pet_context::SUMMARY_REQUEST_RULE))
    }

    impl Provider for TestProvider {
        fn provider_id(&self) -> &str {
            "provider:unit-compact"
        }

        fn default_model_id(&self) -> &str {
            "model:unit-compact"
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
            cancel: pet_kernel::CancelToken,
        ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
            let summary = is_summary(&request);
            self.requests.lock().expect("requests").push(request);
            if summary {
                self.summary_calls.fetch_add(1, Ordering::SeqCst);
            }
            let hold = if summary {
                self.summary_hold.lock().expect("summary hold").clone()
            } else {
                None
            };
            Box::pin(async move {
                if let Some(gate) = hold {
                    tokio::select! {
                        biased;
                        _ = cancel.cancelled() => return Err(ProviderError::cancelled()),
                        permit = gate.acquire() => {
                            if let Ok(permit) = permit {
                                permit.forget();
                            }
                        }
                    }
                }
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

    struct Fixture {
        root: PathBuf,
        workspace: PathBuf,
        store: Store,
        provider: Arc<TestProvider>,
    }

    impl Fixture {
        fn new(label: &str) -> Fixture {
            let root = std::env::temp_dir().join(format!(
                "pet-loop-compact-{label}-{}-{}",
                std::process::id(),
                pet_kernel::time::now_epoch_millis()
            ));
            let _ = std::fs::remove_dir_all(&root);
            let workspace = root.join("workspace");
            std::fs::create_dir_all(&workspace).expect("workspace");
            let store = Store::open(StoreOptions::new(
                root.join("store"),
                "profile:unit",
                "instance:unit",
                1,
            ))
            .expect("store opens");
            Fixture {
                root,
                workspace,
                store,
                provider: Arc::new(TestProvider::new()),
            }
        }

        fn runner(&self) -> TurnRunner {
            let config = LoopConfig {
                provider_id: "provider:unit-compact".to_string(),
                model_id: "model:unit-compact".to_string(),
                ..LoopConfig::default()
            };
            TurnRunner::new(
                self.store.clone(),
                self.provider.clone(),
                ToolRegistry::new(),
                PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&self.workspace), 1)
                    .journal_root(&pet_kernel::paths::display_path(&self.root.join("store"))),
                Arc::new(crate::ProcessVerifier::new()),
                config,
            )
        }

        fn identity(&self) -> Identity {
            Identity::new(
                "profile:unit",
                "instance:unit",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
        }

        fn seed_turns(&self, turns: u64) {
            let mut events = Vec::new();
            for turn in 0..turns {
                let turn_id = format!("turn:seed{}", turn + 1);
                let identity = self.identity().with_turn(&turn_id);
                let task = format!("seeded task {} {}", turn + 1, "x".repeat(900));
                events.push(NewEvent::new(
                    format!("event:seed{}-user", turn + 1),
                    Category::UserIntent,
                    &identity,
                    json!({
                        "submissionId": format!("submission:seed{}", turn + 1),
                        "acceptanceReceiptRef": format!("receipt:seed{}", turn + 1),
                        "intentKind": "user_message",
                        "sourceKind": "cli",
                        "payloadDigest": format!("sha256:{}", "a".repeat(64)),
                        "canonicalizationVersion": "g1-cjson-v1",
                        "contentRef": {
                            "blobId": format!("blob:sha256:{}", "b".repeat(64)),
                            "digest": format!("sha256:{}", "b".repeat(64)),
                            "totalBytes": task.len(),
                            "preview": task,
                            "durability": "fsynced",
                            "reachable": true,
                        },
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
                        "blocks": [{"kind": "text", "text": format!("seeded answer {} {}", turn + 1, "x".repeat(900))}],
                    }),
                ));
            }
            let written = self.store.append_events(events).expect("seed events");
            let last = written
                .iter()
                .map(|event| event.sequence)
                .max()
                .unwrap_or(0);
            self.store
                .publish_through("session:s1", "branch:b1", last)
                .expect("publish seed");
        }

        fn events(&self) -> Vec<EventEnvelope> {
            self.store
                .read_all_events("session:s1", "branch:b1")
                .expect("events")
        }

        fn cleanup(self) {
            let Fixture { root, store, .. } = self;
            drop(store);
            let _ = std::fs::remove_dir_all(root);
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn manual_compaction_reuses_the_cut_and_records_reason_manual_without_a_turn() {
        let fixture = Fixture::new("completed");
        fixture.seed_turns(6);
        let before = fixture.events();
        let runner = fixture.runner();
        let outcome = runner
            .compact_session(
                &fixture.identity(),
                pet_kernel::CancelToken::new(),
                Arc::new(NullDisplay),
            )
            .await
            .expect("compaction runs");
        let record = match outcome {
            SessionCompaction::Completed(record) => record,
            other => panic!("expected completed compaction, got {other:?}"),
        };
        assert_eq!(record.reason, CompactionReason::Manual);
        assert_eq!(record.context_revision, 1);
        assert!(record.from_sequence < record.to_sequence);
        assert!(record.event_id.starts_with("event:compact-"));
        assert_eq!(record.summary_source, SummarySource::Model);
        assert_eq!(record.summary_ref.digest.len(), 71);

        let after = fixture.events();
        assert_eq!(after.len(), before.len() + 1);
        let event = after
            .iter()
            .find(|event| event.category == Category::ContextCompaction)
            .expect("compaction record");
        assert_eq!(event.event_id, record.event_id);
        assert_eq!(event.payload["reason"], json!("manual"));
        assert_eq!(
            event.payload["summaryRef"]["digest"],
            json!(record.summary_ref.digest)
        );
        assert!(event.identity.turn_id.is_none());
        assert!(event
            .identity
            .operation_id
            .as_deref()
            .is_some_and(|id| id.starts_with("operation:compact-")));
        assert!(
            !after.iter().any(|event| matches!(
                event.category,
                Category::UserIntent | Category::ModelMessage | Category::TurnTerminal
            ) && event.event_id.starts_with("event:compact-")),
            "manual compaction never creates a turn transcript or terminal"
        );
        let summary_requests = fixture.provider.summary_requests();
        assert_eq!(summary_requests.len(), 1);
        assert!(summary_requests[0].tools.is_empty());
        fixture.cleanup();
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn manual_compaction_empty_history_and_no_boundary_are_empty_without_summary_requests() {
        let fixture = Fixture::new("empty");
        let runner = fixture.runner();
        let empty = runner
            .compact_session(
                &fixture.identity(),
                pet_kernel::CancelToken::new(),
                Arc::new(NullDisplay),
            )
            .await
            .expect("empty runs");
        assert_eq!(
            empty,
            SessionCompaction::Empty {
                detail: Some("no_history".to_string())
            }
        );
        assert!(fixture.events().is_empty());
        assert_eq!(fixture.provider.summary_calls(), 0);

        fixture.seed_turns(1);
        let single = runner
            .compact_session(
                &fixture.identity(),
                pet_kernel::CancelToken::new(),
                Arc::new(NullDisplay),
            )
            .await
            .expect("single turn runs");
        assert_eq!(
            single,
            SessionCompaction::Empty {
                detail: Some("no_boundary".to_string())
            }
        );
        assert!(fixture
            .events()
            .iter()
            .all(|event| event.category != Category::ContextCompaction));
        assert_eq!(fixture.provider.summary_calls(), 0);
        fixture.cleanup();
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn cancelling_a_manual_compaction_writes_no_record_and_releases_the_call() {
        let fixture = Fixture::new("cancel");
        fixture.seed_turns(6);
        let before = fixture.events().len();
        let gate = Arc::new(Semaphore::new(0));
        fixture.provider.hold_summary(gate.clone());
        let runner = Arc::new(fixture.runner());
        let cancel = pet_kernel::CancelToken::new();
        let cancel_clone = cancel.clone();
        let identity = fixture.identity();
        let task_runner = Arc::clone(&runner);
        let task = tokio::spawn(async move {
            task_runner
                .compact_session(&identity, cancel_clone, Arc::new(NullDisplay))
                .await
        });
        let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(10);
        while fixture.provider.summary_calls() == 0 {
            assert!(
                tokio::time::Instant::now() < deadline,
                "summary never started"
            );
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
        cancel.cancel("user_dismissed", "2026-12-21T00:00:00.000Z");
        let outcome = task
            .await
            .expect("task joins")
            .expect("cancellation is not an error");
        assert_eq!(outcome, SessionCompaction::Cancelled);
        assert_eq!(fixture.events().len(), before);
        assert!(fixture
            .events()
            .iter()
            .all(|event| event.category != Category::ContextCompaction));
        fixture.cleanup();
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn a_fork_while_the_summary_is_in_flight_makes_manual_compaction_stale() {
        let fixture = Fixture::new("stale-fork");
        fixture.seed_turns(6);
        let before = fixture.events().len();
        let gate = Arc::new(Semaphore::new(0));
        fixture.provider.hold_summary(gate.clone());
        let runner = Arc::new(fixture.runner());
        let identity = fixture.identity();
        let task_runner = Arc::clone(&runner);
        let task = tokio::spawn(async move {
            task_runner
                .compact_session(
                    &identity,
                    pet_kernel::CancelToken::new(),
                    Arc::new(NullDisplay),
                )
                .await
        });
        let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(10);
        while fixture.provider.summary_calls() == 0 {
            assert!(
                tokio::time::Instant::now() < deadline,
                "summary never started"
            );
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
        let fork_identity = fixture.identity().with_turn("turn:seed3");
        fixture
            .store
            .record_branch_fork(pet_store::BranchForkRequest::recall(
                &fork_identity,
                "event:fork-stale",
                "branch:fork-stale",
                "turn:seed3",
                "event:seed3-user",
            ))
            .expect("the concurrent fork is durable");
        gate.add_permits(1);
        let outcome = task
            .await
            .expect("compaction task joins")
            .expect("stale is a result, not an error");
        match outcome {
            SessionCompaction::Stale { detail } => {
                assert!(detail.contains("branch:b1"), "{detail}");
                assert!(detail.contains("branch:fork-stale"), "{detail}");
            }
            other => panic!("expected stale manual compaction, got {other:?}"),
        }
        let events = fixture.events();
        assert_eq!(
            events.len(),
            before + 1,
            "only the fork declaration was added; no stale cut was written"
        );
        assert!(events
            .iter()
            .all(|event| event.category != Category::ContextCompaction));
        fixture.cleanup();
    }
}
