//! The one-shot path (`pet-harness run`) and the claim it may make.
//!
//! `contracts/events.schema.json` types a `completed` turn as requiring a
//! `verificationId`, so a turn with no criterion can never complete. This file pins the
//! two halves of that after D4.5-A8:
//!
//! * **A task with no criterion runs.** It used to be refused before the first request,
//!   which was right only while no honest terminal existed. `failed·verification_inconclusive`
//!   (partial delivery + pending items naming the missing criterion) is that terminal, so
//!   refusing now would keep every open task out of this verb for no gain.
//! * **A task with a criterion still has to pass it.** `completed_verified` still comes
//!   from a separate process's verdict, and nothing in this batch introduced a
//!   "no evidence but successful" branch — the exit code says so too.
//!
//! The budget half is pinned as well: a turn with no criterion is still governed by the
//! request ceiling, and reaching it is a terminal, not a hang.

use std::path::PathBuf;
use std::sync::Arc;

use serde_json::json;

use pet_harness::{run_one_shot, ApprovalPolicy, HarnessConfig};
use pet_kernel::event::{Category, TerminalState};
use pet_kernel::ports::{
    BoxFut, Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink,
};
use pet_kernel::{CancelToken, DedupKey, Identity};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-oneshot-{label}-{}-{}",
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

fn write_call(path: &std::path::Path, content: &str) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "fs.write".to_string(),
        arguments: json!({"path": display(path), "content": content}),
        delay_ms: None,
    }
}

/// A provider that panics if it is ever asked anything: used only by the case that must
/// prove a *refused submission* still starts nothing.
struct UnreachableProvider;

impl Provider for UnreachableProvider {
    fn provider_id(&self) -> &str {
        "test-unreachable"
    }

    fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
        Some(pet_kernel::ports::ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8_192,
        })
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        _sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            panic!("the model must not be called: the submission itself is invalid");
        })
    }
}

/// The terminal record, read back from the store the one-shot call wrote it to.
fn terminal_payload(root: &std::path::Path) -> serde_json::Value {
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:local",
        "instance:oneshot-reader",
        1,
    ))
    .expect("store reopens for reading");
    let mut last = None;
    for session in store
        .list_sessions("profile:local", "backend:local-harness", None, 64)
        .expect("sessions")
        .into_iter()
        .map(|row| (row.session_id, row.branch_id))
    {
        for event in store
            .read_all_events(&session.0, &session.1)
            .expect("events")
        {
            if event.category == Category::TurnTerminal {
                last = Some(event.payload);
            }
        }
    }
    last.expect("a turn_terminal was written")
}

// ---------------------------------------------------------------------------
// 1. No criterion: it runs, and it says nobody judged it
// ---------------------------------------------------------------------------

/// The one-shot path for a submission that declared no criterion (W30-N07): the answer is
/// delivered, nothing was in a position to judge it, so the turn ends
/// `delivered_unverified · delivered_without_criteria` with exit code 5 — not `failed`,
/// which would call an unjudged delivery a failure, and not `completed`, which nothing
/// verified.
#[tokio::test(flavor = "multi_thread")]
async fn a_task_without_a_criterion_runs_and_is_delivered_unverified() {
    let root = temp_root("no-verification");
    let file = root.join("workspace").join("report.txt");
    // The model does the work and answers. Nothing anywhere can judge that answer.
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&file, "the report body")]),
        ScriptedTurn::text("报告写好了，放在 workspace/report.txt。"),
    ])));
    let config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    let report = run_one_shot(
        config,
        json!({
            "text": "把这份实验报告补完，个人信息用 姓名 张三、学号 00000000",
            "sessionId": "session:oneshot-a8",
            "branchId": "branch:main"
        }),
        provider.clone(),
        ApprovalPolicy::Allow,
    )
    .await
    .expect("an open task runs on the one-shot path");

    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(
        report.reason_codes[0].code, "delivered_without_criteria",
        "nothing judged this turn, and the code says so: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.exit_code, 5,
        "delivered-but-unverified has its own exit code, not the failure code"
    );
    assert_eq!(report.verification_id, None);
    assert_eq!(report.verification_verdict, None);
    assert!(report.model_calls >= 1, "the task really ran: {report:?}");
    assert!(
        provider.call_count() >= 1,
        "the provider was asked — that is the whole point of removing the refusal"
    );

    let terminal = terminal_payload(&root);
    assert_eq!(terminal["terminalState"], "delivered_unverified");
    assert_eq!(
        terminal["reasonCodes"][0]["code"],
        "delivered_without_criteria"
    );
    assert!(
        terminal["verificationId"].is_null(),
        "the fifth state names no verification, explicitly: {terminal}"
    );
    let pending = terminal["pendingItems"].as_array().expect("pendingItems");
    assert!(
        pending
            .iter()
            .any(|item| item.as_str().unwrap_or_default().contains("verification")),
        "the record names the missing criterion: {terminal}"
    );
    assert!(
        !terminal["partialResultsRef"].is_null(),
        "the turn wrote a file, so partial results survive: {terminal}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2. A criterion still decides completion
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_task_with_a_passing_criterion_still_completes_verified() {
    let root = temp_root("with-verification");
    let file = root.join("workspace").join("report.txt");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&file, "the final version")]),
        ScriptedTurn::text("报告写好并核对过了。"),
    ])));
    let config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    let report = run_one_shot(
        config,
        json!({
            "text": "写一份报告",
            "sessionId": "session:oneshot-verified",
            "branchId": "branch:main",
            "verification": {
                "command": if cfg!(windows) {
                    json!(["cmd", "/c", "exit 0"])
                } else {
                    json!(["sh", "-c", "exit 0"])
                },
                "cwd": display(&root.join("workspace")),
                "expectExitCode": 0
            }
        }),
        provider,
        ApprovalPolicy::Allow,
    )
    .await
    .expect("a declared criterion runs");

    assert_eq!(report.terminal_state, TerminalState::Completed);
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    assert!(
        report.verification_id.is_some(),
        "completion is still covered by an independent verdict"
    );
    assert_eq!(
        report.verification_verdict,
        Some(pet_kernel::Verdict::Verified)
    );
    assert_eq!(report.exit_code, 0);

    let terminal = terminal_payload(&root);
    assert_eq!(terminal["terminalState"], "completed");
    assert!(
        terminal["verificationId"].is_string(),
        "a completed turn still names its verification: {terminal}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3. The budget is still a bound, not a hope
// ---------------------------------------------------------------------------

/// A model that keeps asking for tools and never answers. With no criterion the turn
/// cannot complete anyway — but it must still stop at the request ceiling and say why,
/// instead of running until something else kills it.
#[tokio::test(flavor = "multi_thread")]
async fn an_open_task_is_still_stopped_by_its_request_ceiling() {
    let root = temp_root("ceiling");
    let file = root.join("workspace").join("note.txt");
    // The script repeats its last turn forever, so only the ceiling can end this.
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&file, "step")]),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.loop_config.budget.max_model_requests = Some(3);
    let report = run_one_shot(
        config,
        json!({
            "text": "一直写下去",
            "sessionId": "session:oneshot-ceiling",
            "branchId": "branch:main"
        }),
        provider,
        ApprovalPolicy::Allow,
    )
    .await
    .expect("the turn ends at the ceiling");

    // A resource ceiling keeps its own terminal (contracts/turn-lifecycle §2.1): the
    // fact that ended this turn is the budget, and the record says so instead of being
    // rewritten into a verdict nobody produced.
    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "{:?}",
        report.reason_codes
    );
    let code = report.reason_codes[0].code.as_str();
    assert!(
        code == "budget_user_limit" || code == "budget_tokens",
        "a bounded stop names the budget that fired: {:?}",
        report.reason_codes
    );
    assert!(
        report.model_calls <= 4,
        "3 requests plus at most the documented overrun: {report:?}"
    );
    assert_eq!(
        report.exit_code, 3,
        "budget_exhausted has its own exit code"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 4. Nothing was ever completed without evidence
// ---------------------------------------------------------------------------

/// The refusal that used to guard this verb is gone, so the guard has to be the record:
/// a submission whose *shape* is invalid still starts nothing (that check is about the
/// payload, not about the criterion).
#[tokio::test(flavor = "multi_thread")]
async fn an_invalid_verification_spec_still_starts_nothing() {
    let root = temp_root("bad-spec");
    let config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    let error = run_one_shot(
        config,
        json!({
            "text": "x",
            "sessionId": "session:oneshot-bad",
            "branchId": "branch:main",
            "verification": {"command": [], "cwd": ".", "expectExitCode": 0}
        }),
        Arc::new(UnreachableProvider),
        ApprovalPolicy::Allow,
    )
    .await
    .expect_err("an empty command is not a criterion");
    assert!(error.contains("verification.command"), "{error}");
    let _ = std::fs::remove_dir_all(&root);
}

// `DedupKey`/`Identity` are what the one-shot path builds internally; the import keeps
// this file honest about that shape without re-deriving it in the tests above.
#[allow(dead_code)]
fn _identity_shape() -> (Identity, DedupKey) {
    let identity = Identity::new(
        "profile:local",
        "instance:i",
        1,
        "backend:b",
        "session:s",
        "branch:m",
    );
    (
        identity.clone(),
        DedupKey::from_identity(&identity, "submission:x"),
    )
}
