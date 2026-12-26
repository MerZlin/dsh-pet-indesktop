//! A budget trigger must not throw away work that an independent process already
//! passed.
//!
//! The real failure this covers: a turn on a real directory made all 72 of its tool
//! calls successfully and would have satisfied its three verification criteria, and
//! then — one step before the next model request — 426 039 tokens crossed a 400 000
//! budget. The terminal said `budget_exhausted` with `verificationId=null`, so a
//! finished, verifiable artifact was reported as "the budget ran out".
//!
//! The rule these tests pin: the model still cannot approve itself, but resource
//! exhaustion is not a verdict on the work. A turn that carries a verification spec
//! and hits a budget runs the *existing* independent verifier once — no model request
//! — and lets the verdict decide. Verified ⇒ `completed·completed_verified`, with the
//! budget trigger, the token numbers and the snapshot digest stated in the terminal
//! record. Not verified ⇒ the budget terminal stays, carrying the `verificationId`
//! and the failure evidence. Cancel and unknown-side-effect turns never run a command
//! after the fact.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{Category, EventEnvelope, TerminalState, Verdict};
use pet_kernel::ports::{BoxFut, PermissionMode, VerificationOutcome, Verifier, VerifyContext};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-budget-verify-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn contracts_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
}

fn load_schema(name: &str) -> Value {
    let path = contracts_dir().join(name);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

fn validator(schema: Value) -> jsonschema::Validator {
    jsonschema::validator_for(&schema)
        .unwrap_or_else(|error| panic!("schema does not compile: {error}"))
}

fn assert_valid(validator: &jsonschema::Validator, instance: &Value, what: &str) {
    let errors: Vec<String> = validator
        .iter_errors(instance)
        .map(|error| format!("{} at {}", error, error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "{what} is not schema-valid:\n{}\ninstance: {}",
        errors.join("\n"),
        serde_json::to_string_pretty(instance).unwrap_or_default()
    );
}

/// Both new terminal shapes are checked against the *shipped* schemas, not against a
/// reading of them: a completed turn whose detail explains the budget, and a budget
/// terminal that names the verification that did not rescue it.
fn assert_contracts_hold(store: &Store, events: &[EventEnvelope], label: &str) {
    let events_validator = validator(load_schema("events.schema.json"));
    for event in events {
        let value = serde_json::to_value(event).expect("event serializes");
        assert_valid(
            &events_validator,
            &value,
            &format!("{label} event {} ({:?})", event.event_id, event.category),
        );
    }
    let verification_validator = validator(load_schema("verification.schema.json"));
    if let Some(evidence) = events
        .iter()
        .find(|event| event.category == Category::VerificationEvidence)
    {
        let digest = evidence.payload["verificationResultDigest"]
            .as_str()
            .expect("digest");
        let blob = store.get_blob(digest).expect("verification result blob");
        let result: Value = serde_json::from_slice(&blob).expect("verification result JSON");
        assert_valid(&verification_validator, &result, label);
    }
}

/// Counts how many times the turn asked the verifier, so "exactly one run, and none
/// on a cancelled turn" is an assertion instead of a claim.
struct CountingVerifier {
    inner: ProcessVerifier,
    runs: AtomicU64,
}

impl CountingVerifier {
    fn new() -> CountingVerifier {
        CountingVerifier {
            inner: ProcessVerifier::new(),
            runs: AtomicU64::new(0),
        }
    }

    fn runs(&self) -> u64 {
        self.runs.load(Ordering::SeqCst)
    }
}

impl Verifier for CountingVerifier {
    fn verify<'a>(&'a self, ctx: VerifyContext) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        self.runs.fetch_add(1, Ordering::SeqCst);
        self.inner.verify(ctx)
    }
}

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    verifier: Arc<CountingVerifier>,
    identity: Identity,
    workspace: PathBuf,
    file: PathBuf,
}

/// Two requests of 20 tokens each against a 25-token budget: the first answer's tool
/// call runs, then the budget trigger lands on the next model turn — the shape of the
/// real incident, where the work was already on disk when the ceiling was crossed.
fn budget_then_work_lands(label: &str, content: &str) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let file = workspace.join("report.txt");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:budget",
        1,
    ))
    .expect("store opens");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({"path": display(&file), "content": content}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("the report is written"),
    ]);
    let provider = Arc::new(ScriptedProvider::new(script));
    Fixture {
        root,
        store,
        provider,
        verifier: Arc::new(CountingVerifier::new()),
        identity: Identity::new(
            "profile:test",
            "instance:budget",
            1,
            "backend:local-harness",
            "session:s1",
            "branch:b1",
        )
        .with_turn("turn:t1"),
        workspace,
        file,
    }
}

impl Fixture {
    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn runner(&self) -> TurnRunner {
        self.runner_with(|_| {})
    }

    fn runner_with(&self, tweak: impl FnOnce(&mut LoopConfig)) -> TurnRunner {
        let mut config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            interactive: true,
            ui_available: true,
            mode: PermissionMode::Interactive,
            ..LoopConfig::default()
        };
        config.budget.max_tokens = Some(25);
        tweak(&mut config);
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            self.verifier.clone(),
            config,
        )
    }

    fn control(&self, cancel: CancelToken) -> TurnControl {
        TurnControl {
            cancel,
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn categories(&self) -> Vec<Category> {
        self.events().iter().map(|event| event.category).collect()
    }
}

/// The argv runs verbatim, so it uses the OS-native form the shell needs.
fn verification_for(file: &Path, expected_content: &str) -> Value {
    let workspace = file.parent().expect("parent");
    json!({
        "command": ["cmd", "/c", "type", pet_kernel::paths::native_path(&display(file))],
        "cwd": display(workspace),
        "expectExitCode": 0,
        "expectFile": display(file),
        "expectDigest": sha256_digest(expected_content.as_bytes()),
    })
}

fn parse_spec(value: &Value) -> pet_kernel::VerifySpec {
    pet_kernel::VerifySpec {
        mode: pet_kernel::VerifyMode::Command,
        command: value
            .get("command")
            .and_then(|command| command.as_array())
            .map(|items| {
                items
                    .iter()
                    .filter_map(|item| item.as_str().map(str::to_string))
                    .collect()
            })
            .expect("command"),
        cwd: PathBuf::from(value.get("cwd").and_then(|cwd| cwd.as_str()).expect("cwd")),
        expect_exit_code: 0,
        expect_file: value
            .get("expectFile")
            .and_then(|path| path.as_str())
            .map(PathBuf::from),
        expect_digest: value
            .get("expectDigest")
            .and_then(|digest| digest.as_str())
            .map(str::to_string),
        artifacts: Vec::new(),
    }
}

fn request(fixture: &Fixture, text: &str, verification: Option<Value>) -> TurnRequest {
    let payload = json!({"text": text, "verification": verification});
    let dedup = DedupKey::from_identity(&fixture.identity, "submission:sub1");
    let receipt = match fixture
        .store
        .accept_submission(&dedup, &payload, "receipt:r1", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    TurnRequest {
        identity: fixture.identity.clone(),
        submission_id: "submission:sub1".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: text.to_string(),
        verification: verification.map(|value| parse_spec(&value)),
        attachments: Vec::new(),
    }
}

/// The reported failure, inverted: the work is on disk and the criteria hold, so the
/// budget trigger must not be the last word — and the model still must not be the one
/// saying so.
#[tokio::test(flavor = "multi_thread")]
async fn a_verified_turn_completes_after_its_budget_is_exhausted() {
    let fixture = budget_then_work_lands("verified", "quarterly report body");
    let runner = fixture.runner();
    let report = runner
        .run_turn(
            request(
                &fixture,
                "write the report",
                Some(verification_for(&fixture.file, "quarterly report body")),
            ),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "a verified artifact must not be reported as a budget casualty: {:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 0);
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(
        report.verification_id.as_deref(),
        Some("verification:t1"),
        "the terminal must name the verification that decided it"
    );
    assert_eq!(report.reason_codes.len(), 1);
    assert_eq!(report.reason_codes[0].code, "completed_verified");

    // The budget event is not hidden: the same code, the same two numbers, and the
    // snapshot digest stay readable in the terminal record.
    let detail = report.reason_codes[0]
        .detail
        .clone()
        .expect("the completion must state where it came from");
    assert!(
        detail.contains("budget_tokens"),
        "the detail must name the trigger that stopped the turn: {detail:?}"
    );
    assert!(
        detail.contains("40") && detail.contains("25"),
        "the detail must keep the observed and limit token numbers: {detail:?}"
    );
    assert!(
        detail.contains("independent verification"),
        "the detail must say an independent verification decided it: {detail:?}"
    );
    assert!(
        detail.contains("blob:sha256:"),
        "the detail must cite the budget snapshot it did not throw away: {detail:?}"
    );
    assert!(
        detail.len() <= 1024,
        "reason detail has a contract cap: {detail:?}"
    );

    // Zero new model requests after the trigger, and the verifier ran exactly once.
    assert_eq!(report.model_calls, 2, "{report:?}");
    assert_eq!(
        fixture.provider.call_count(),
        2,
        "the budget must not be paid for with one more request"
    );
    assert_eq!(
        fixture.verifier.runs(),
        1,
        "the verifier runs once, not in a loop"
    );

    // Independently verified means the evidence is on the record, before the terminal,
    // and the completion announcement still consists of both records.
    let categories = fixture.categories();
    let position = |category: Category| {
        categories
            .iter()
            .position(|candidate| *candidate == category)
            .unwrap_or_else(|| panic!("{category:?} missing from {categories:?}"))
    };
    assert!(position(Category::VerificationEvidence) < position(Category::Delivery));
    assert!(position(Category::Delivery) < position(Category::TurnTerminal));
    let events = fixture.events();
    let evidence = events
        .iter()
        .find(|event| event.category == Category::VerificationEvidence)
        .expect("the verdict is durable");
    assert_eq!(evidence.payload["verdict"], "verified");
    let delivery = events
        .iter()
        .find(|event| event.category == Category::Delivery)
        .expect("completion is announced, not just decided");
    assert_eq!(delivery.payload["partial"], false);
    assert_eq!(delivery.payload["verificationId"], "verification:t1");
    assert_contracts_hold(&fixture.store, &events, "completed after budget");

    // The artifact itself is intact — that is what was verified.
    assert_eq!(
        std::fs::read_to_string(&fixture.file).expect("file exists"),
        "quarterly report body"
    );
    fixture.cleanup();
}

/// A verifier that does not pass must not rescue the turn: the budget terminal stays,
/// and now carries the verdict and its evidence instead of `verificationId=null`.
#[tokio::test(flavor = "multi_thread")]
async fn a_failed_verification_keeps_the_budget_terminal_with_its_evidence() {
    let fixture = budget_then_work_lands("failed", "a draft that does not match");
    let runner = fixture.runner();
    let report = runner
        .run_turn(
            request(
                &fixture,
                "write the report",
                // The digest belongs to text the turn never wrote.
                Some(verification_for(
                    &fixture.file,
                    "the expected final version",
                )),
            ),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "a failed verification must not become a completion: {:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 3);
    assert_eq!(report.reason_codes[0].code, "budget_tokens");
    assert_eq!(
        report.verification_id.as_deref(),
        Some("verification:t1"),
        "the budget terminal must say a verification was tried and what it said"
    );
    let detail = report.reason_codes[0]
        .detail
        .clone()
        .expect("a budget terminal requires a detail");
    assert!(
        detail.contains("independent verification"),
        "the detail must report the failed verification: {detail:?}"
    );
    assert!(
        detail.contains("blob:sha256:"),
        "the detail must cite the verification evidence: {detail:?}"
    );
    assert!(
        detail.contains("40") && detail.contains("25"),
        "the original budget numbers must survive: {detail:?}"
    );
    assert!(detail.len() <= 1024, "{detail:?}");

    assert_eq!(report.model_calls, 2, "{report:?}");
    assert_eq!(fixture.provider.call_count(), 2);
    assert_eq!(fixture.verifier.runs(), 1);

    let events = fixture.events();
    let evidence = events
        .iter()
        .find(|event| event.category == Category::VerificationEvidence)
        .expect("the failed verdict is still durable evidence");
    assert_eq!(evidence.payload["verdict"], "failed");
    assert_contracts_hold(&fixture.store, &events, "budget after failed verification");
    fixture.cleanup();
}

/// No spec, no verification: a budget terminal stays exactly what it was, with no
/// verifier run and no extra model request.
#[tokio::test(flavor = "multi_thread")]
async fn a_budget_without_a_spec_is_unchanged() {
    let fixture = budget_then_work_lands("no-spec", "unchecked body");
    let runner = fixture.runner();
    let report = runner
        .run_turn(
            request(&fixture, "write the report", None),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.exit_code, 3);
    assert_eq!(report.reason_codes[0].code, "budget_tokens");
    assert_eq!(
        report.verification_id, None,
        "a turn with no spec has nothing to name"
    );
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        !detail.contains("independent verification"),
        "nothing was verified, so nothing may claim it: {detail:?}"
    );
    assert_eq!(report.model_calls, 2);
    assert_eq!(fixture.verifier.runs(), 0, "no spec means no command runs");
    let events = fixture.events();
    assert!(
        !events
            .iter()
            .any(|event| event.category == Category::VerificationEvidence),
        "an unverified turn must not carry verification evidence"
    );
    assert_contracts_hold(&fixture.store, &events, "budget without a spec");
    fixture.cleanup();
}

/// The wall-clock dimension takes the same road, and the sharpest version of it: the
/// clock is already over its budget on the first loop iteration, so the turn never gets
/// to work — and the artifacts it was asked to check are already correct. Dropping them
/// because a clock ran out would be the same bug in a different unit.
///
/// What the trigger does buy is the delivery: exactly one bounded wrap-up request, asked
/// with no tools, counted, and never a second (D4.5-A4). Before that ruling this turn
/// made *no* request and handed the user a `completed` with an empty body and nothing
/// saying the answer was missing.
#[tokio::test(flavor = "multi_thread")]
async fn a_wall_clock_trigger_before_the_first_request_still_lets_the_verifier_decide() {
    let fixture = budget_then_work_lands("wall-clock", "written before the turn");
    // The work exists before the turn starts: what is in question is only whether the
    // harness reports it or throws it away.
    std::fs::write(&fixture.file, "written before the turn").expect("pre-written artifact");
    let runner = fixture.runner_with(|config| {
        config.budget.max_wall_clock_ms = 1;
        config.wall_clock_explicit = true;
        config.budget.max_model_requests = Some(32);
    });
    let report = runner
        .run_turn(
            request(
                &fixture,
                "write the report",
                Some(verification_for(&fixture.file, "written before the turn")),
            ),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    assert_eq!(report.verification_id.as_deref(), Some("verification:t1"));
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("budget_wall_clock"),
        "the trigger must be named for the dimension that fired: {detail:?}"
    );
    assert_eq!(
        report.model_calls, 1,
        "the clock is spent, so the only request left is the one delivery request"
    );
    assert_eq!(fixture.provider.call_count(), 1);
    let last = fixture
        .provider
        .last_request()
        .expect("the wrap-up request");
    assert!(
        last.tools.is_empty(),
        "the delivery request carries no tools: the work is over"
    );
    assert_eq!(
        report.request_usage.len(),
        1,
        "the delivery request is booked like any other"
    );
    let deliveries: Vec<Value> = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::Delivery)
        .map(|event| event.payload)
        .collect();
    assert_eq!(deliveries.len(), 1, "{:?}", report.reason_codes);
    assert!(
        deliveries[0]["pendingItems"]
            .as_array()
            .map(|items| items
                .iter()
                .any(|item| item.as_str().unwrap_or_default().contains("answer")))
            .unwrap_or(false),
        "a verified turn that delivered no words says so: {:?}",
        deliveries[0]
    );
    assert_eq!(fixture.verifier.runs(), 1);
    assert_contracts_hold(&fixture.store, &fixture.events(), "completed after clock");
    fixture.cleanup();
}

/// A cancelled turn must not run a command after the fact, budget or no budget.
#[tokio::test(flavor = "multi_thread")]
async fn a_cancelled_turn_never_runs_the_verifier() {
    let fixture = budget_then_work_lands("cancelled", "body nobody will check");
    let runner = fixture.runner();
    let cancel = CancelToken::new();
    cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
    let report = runner
        .run_turn(
            request(
                &fixture,
                "write the report",
                Some(verification_for(&fixture.file, "body nobody will check")),
            ),
            fixture.control(cancel),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.exit_code, 4);
    assert_eq!(
        fixture.verifier.runs(),
        0,
        "a cancel settles without starting a process"
    );
    assert_eq!(report.model_calls, 0);
    fixture.cleanup();
}

/// Astra 终审 P1 的反例：**预算耗尽 + 产物验证失败**时，终态不许冒充完成、失败证据与
/// 剩余项都要看得见，而且**一个额外模型请求都不许发**（不给"再试一次"留隐性额度）。
///
/// 与 `a_failed_verification_keeps_the_budget_terminal_with_its_evidence` 的区别：那条钉
/// 终态与理由文字，这条把三件事一次钉死——(1) 交付上写着"这是草稿、没被确认"的剩余项；
/// (2) 除提交那一条之外**没有**任何 follow-up 用户意图（本批不加隐性重试）；
/// (3) 模型请求数与验证运行数都停在收口那一刻。
#[tokio::test(flavor = "multi_thread")]
async fn budget_exhaustion_with_a_failing_verifier_never_pretends_completion() {
    let fixture = budget_then_work_lands("review-p1", "a draft that does not match");
    let runner = fixture.runner();
    let report = runner
        .run_turn(
            request(
                &fixture,
                "write the report",
                Some(verification_for(
                    &fixture.file,
                    "the expected final version",
                )),
            ),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("the turn ends");

    // (1) 终态：预算耗尽，绝不是"完成/已验证"。
    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "a failed verification at the budget must not read as a completion: {:?}",
        report.reason_codes
    );
    assert_ne!(report.terminal_state, TerminalState::Completed);
    assert_eq!(report.reason_codes[0].code, "budget_tokens");

    // (2) 失败证据可见：理由里点名独立验证跑过、返回了什么、证据 blob 在哪。
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("independent verification") && detail.contains("blob:sha256:"),
        "the failed verdict and its evidence must be readable on the terminal: {detail:?}"
    );

    // (3) 剩余项可见：交付里那条"未确认的草稿"必须上屏（不是只活在日志里）。
    let events = fixture.events();
    let deliveries: Vec<Value> = events
        .iter()
        .filter(|event| event.category == Category::Delivery)
        .map(|event| event.payload.clone())
        .collect();
    assert_eq!(deliveries.len(), 1, "{:?}", report.reason_codes);
    let pending: Vec<String> = deliveries[0]["pendingItems"]
        .as_array()
        .expect("a draft delivery carries pendingItems")
        .iter()
        .map(|item| item.as_str().unwrap_or_default().to_string())
        .collect();
    assert!(
        pending
            .iter()
            .any(|item| item.contains("did not confirm the work")),
        "the delivery has to say the verification did not confirm the work: {pending:?}"
    );

    // (4) 零新请求：提交那一条之外没有 follow-up，模型/验证都停在收口那一刻。
    let intents = events
        .iter()
        .filter(|event| event.category == Category::UserIntent)
        .count();
    assert_eq!(
        intents, 1,
        "budget exhaustion must not buy another model turn: {intents} user intents"
    );
    assert_eq!(report.model_calls, 2, "{report:?}");
    assert_eq!(fixture.provider.call_count(), 2);
    assert_eq!(fixture.verifier.runs(), 1);
    assert_contracts_hold(
        &fixture.store,
        &events,
        "budget after failed verification (review)",
    );
    fixture.cleanup();
}
