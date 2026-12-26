//! **W8-BUDGET ②**: a single model request that outlives this build's per-request cap
//! ends the turn, and the artifacts the turn already wrote still deserve their own
//! verdict.
//!
//! The shape comes from `evidence/45/H0-D-REAL-DOCS-DATA` §4.2, sample `t05-table`:
//! the last model request exceeded the 120 s per-request cap and was abandoned, so the
//! turn settled `failed·provider_error` — while the external verifier graded the same
//! artifacts **green** (exit 0, `U3`/`U8`/`U11` all pass). The product's own record said
//! `verificationId: null`: no verdict existed at all, because the loop never ran the
//! declared verification on that path. A reader of the product's record could only read
//! "the task failed", and that is a different fact from "one request took too long".
//!
//! The rules this pins (`contracts/turn-lifecycle.md` §2.2, §2.3; the plan's F-table
//! ruling that the terminal state and the verification badge are two ledgers):
//!
//! * the terminal stays `failed` with the registered code `provider_error` — nothing is
//!   turned into a fake `completed`, and the code stays one every existing consumer
//!   already maps (the reason-code set is closed, and an unknown code reads as
//!   "status unknown" on the product side);
//! * the detail names the per-request cap, and names the verifier's verdict separately;
//! * the turn records the verdict it did get (`verificationId` + `verification_verdict`),
//!   so "the work is done" and "the request timed out" are both readable.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::json;

use pet_kernel::event::{FinishReason, TerminalState, Verdict};
use pet_kernel::ports::{
    BoxFut, ModelLimits, Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink,
    ToolCallDraft, Usage,
};
use pet_kernel::{
    AcceptOutcome, AcceptanceReceipt, CancelToken, DedupKey, Identity, IntentKind, VerifyMode,
    VerifySpec,
};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};

const TEST_LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

enum Step {
    Answer(ProviderOutcome),
    /// A request the endpoint serves too slowly: the caller's own bound fires first.
    Hang(Duration),
}

struct ScriptedProvider {
    steps: Mutex<VecDeque<Step>>,
    calls: AtomicU64,
}

impl ScriptedProvider {
    fn new(steps: Vec<Step>) -> ScriptedProvider {
        ScriptedProvider {
            steps: Mutex::new(steps.into()),
            calls: AtomicU64::new(0),
        }
    }

    fn calls(&self) -> u64 {
        self.calls.load(Ordering::SeqCst)
    }
}

impl Provider for ScriptedProvider {
    fn provider_id(&self) -> &str {
        "test-w8-cap"
    }

    fn default_model_id(&self) -> &str {
        "test-w8-cap-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(TEST_LIMITS)
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            self.calls.fetch_add(1, Ordering::SeqCst);
            let step = self
                .steps
                .lock()
                .expect("steps")
                .pop_front()
                .expect("the script states every request this turn may make");
            match step {
                Step::Hang(duration) => {
                    tokio::time::sleep(duration).await;
                    Err(ProviderError::new(
                        pet_kernel::ports::ProviderErrorClass::Transport,
                        "the test's slow request finally came back",
                    ))
                }
                Step::Answer(outcome) => {
                    for call in &outcome.tool_calls {
                        sink.on_tool_call(call.clone());
                    }
                    sink.on_usage(outcome.usage.clone());
                    Ok(outcome)
                }
            }
        })
    }
}

fn write_answer(path: &Path, usage: Usage) -> Step {
    Step::Answer(ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage,
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.write".to_string(),
            arguments: json!({"path": display(path), "content": "the artifact the turn wrote\n"}),
        }],
        attempts: 1,
    })
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-w8-cap-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// A verifier that grades the artifact the turn wrote: exit 0 iff `out.txt` exists with
/// the expected bytes. It is a separate process like the real one, and it is the
/// turn's declaration, not something the model can author.
fn artifact_verify_spec(workspace: &Path) -> VerifySpec {
    let argv: Vec<String> = if cfg!(windows) {
        ["cmd", "/c", "type out.txt"]
            .iter()
            .map(|part| part.to_string())
            .collect()
    } else {
        ["sh", "-c", "cat out.txt"]
            .iter()
            .map(|part| part.to_string())
            .collect()
    };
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

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

impl Fixture {
    fn new(label: &str, steps: impl FnOnce(&Path) -> Vec<Step>) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:w8",
            1,
        ))
        .expect("store opens");
        let target = workspace.join("out.txt");
        let steps = steps(&target);
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(steps)),
            identity: Identity::new(
                "profile:test",
                "instance:w8",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            workspace,
        }
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn request(&self, text: &str) -> TurnRequest {
        let spec = artifact_verify_spec(&self.workspace);
        let payload = json!({
            "text": text,
            "verification": {
                "command": spec.command,
                "cwd": display(&self.workspace),
                "expectExitCode": 0,
            },
        });
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt: AcceptanceReceipt = match self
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
            intent_kind: IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: Some(spec),
            attachments: Vec::new(),
        }
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    async fn run(self: &Arc<Self>, text: &str) -> TurnReport {
        let config = LoopConfig {
            provider_id: self.provider.provider_id().to_string(),
            model_id: "test-w8-cap-model".to_string(),
            // The artifact has to be really written, so the verdict is about real work:
            // a non-interactive run refuses the write before it reaches the workspace.
            interactive: true,
            ui_available: true,
            mode: pet_kernel::ports::PermissionMode::Interactive,
            // The defect the sample shows: one request outlives the build's cap while
            // the turn's own wall clock is nowhere near spent.
            request_timeout_ms: 100,
            budget: pet_loop::BudgetConfig {
                max_model_requests: Some(8),
                max_wall_clock_ms: 120_000,
                max_tokens: None,
            },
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
            .run_turn(self.request(text), self.control())
            .await
            .expect("the turn runs")
    }
}

/// The `t05-table` shape: the artifact is written, then the next request outlives the
/// per-request cap. The pieces of the turn that are *done* have to stay readable as
/// done, next to a terminal that says what actually stopped it.
#[tokio::test(flavor = "multi_thread")]
async fn a_per_request_cap_still_reports_the_verdict_on_the_artifacts() {
    let fixture = Arc::new(Fixture::new("cap-verdict", |target| {
        vec![
            write_answer(target, Usage::reported(1_200, 60)),
            Step::Hang(Duration::from_secs(5)),
        ]
    }));
    let report = fixture.run("write the artifact, then take too long").await;

    let codes = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect::<Vec<_>>();
    let detail = report
        .reason_codes
        .iter()
        .filter_map(|code| code.detail.clone())
        .collect::<Vec<_>>()
        .join(" | ");
    println!(
        "W8-② observed: terminal={:?} codes={codes:?} verificationId={:?} verdict={:?} \
         modelCalls={}",
        report.terminal_state,
        report.verification_id,
        report.verification_verdict,
        report.model_calls
    );
    println!("W8-② detail: {detail}");

    // The artifact really is on disk, so the verdict below is about real work.
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("out.txt")).unwrap_or_default(),
        "the artifact the turn wrote\n"
    );
    assert_eq!(
        fixture.provider.calls(),
        2,
        "the cap stops the second request"
    );

    // 1. The terminal is unchanged and legal: a registered code the closed registry
    //    allows for `failed`, not a new one and not a fake `completed`.
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(codes, vec!["provider_error".to_string()]);
    assert!(pet_kernel::event::REASON_CODES_FAILED.contains(&"provider_error"));

    // 2. The reason says which ceiling fired, so the turn cannot be read as "the work
    //    failed".
    assert!(
        detail.contains("request cap"),
        "the detail has to name the per-request ceiling, got {detail:?}"
    );
    assert!(
        !detail.contains("verification failed"),
        "a request timeout is not a verdict on the work: {detail:?}"
    );

    // 3. The artifact verdict is its own ledger, and it exists.
    assert!(
        report.verification_id.is_some(),
        "the declared verification never ran, so the turn has no artifact verdict at all: \
         verificationId={:?}",
        report.verification_id
    );
    assert_eq!(
        report.verification_verdict,
        Some(Verdict::Verified),
        "the artifacts are on disk and the declared verifier passes them; \
         verificationId={:?}",
        report.verification_id
    );
    assert!(
        detail.contains("verification"),
        "the terminal has to carry the verdict it did get, got {detail:?}"
    );

    fixture.cleanup();
}

/// The control: a cap-fired turn whose declared verification **fails** must not be
/// rescued by running it. The verdict is recorded, and the terminal stays failed.
#[tokio::test(flavor = "multi_thread")]
async fn a_failing_verdict_does_not_rescue_a_cap_fired_turn() {
    let fixture = Arc::new(Fixture::new("cap-verdict-failed", |_target| {
        vec![Step::Hang(Duration::from_secs(5))]
    }));
    let report = fixture.run("take too long before writing anything").await;
    println!(
        "W8-② control observed: terminal={:?} codes={:?} verificationId={:?} verdict={:?}",
        report.terminal_state,
        report
            .reason_codes
            .iter()
            .map(|code| code.code.as_str())
            .collect::<Vec<_>>(),
        report.verification_id,
        report.verification_verdict
    );
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "provider_error");
    assert_eq!(
        report.verification_verdict,
        Some(Verdict::Failed),
        "the artifact was never written, so the declared verifier fails it"
    );
    fixture.cleanup();
}
